#!/usr/bin/env python3
"""
az_inventory — Azure Resource Hierarchy & Inventory CLI  (KQL-powered)

Uses Azure Resource Graph (KQL) for efficient, cross-subscription queries.
All operations are READ-ONLY and idempotent.

Install once:
    uv pip install -r requirements-az-inventory.txt

Usage:
    python az_inventory.py --help
    python az_inventory.py diag                          # diagnose auth & scope
    python az_inventory.py mg-tree --show-subs
    python az_inventory.py subs --mg LandingZones
    python az_inventory.py rgs  --mg LandingZones --location eastus
    python az_inventory.py res  --mg LandingZones --summary
    python az_inventory.py res  --sub <id> --grouped
    python az_inventory.py res  --mg LandingZones --csv > inventory.csv

HOW mg-tree works without tenant-scope Reader:
    Instead of querying the 'microsoft.management/managementgroups' container
    (which requires explicit MG scope in Resource Graph), we reconstruct the
    full hierarchy from the 'managementGroupAncestorsChain' property embedded
    in every subscription resource.  This works with ordinary subscription-level
    Reader access and requires only ONE KQL call.
"""

from __future__ import annotations

import csv
import json
import math
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from itertools import groupby
from typing import Any, Optional

# ── Graceful dependency check ──────────────────────────────────────────────────
_missing: list[str] = []
try:
    import typer
    from typer import Option
except ImportError:
    _missing.append("typer[all]")

try:
    from rich.columns import Columns
    from rich.console import Console
    from rich.panel import Panel
    from rich.progress import Progress, SpinnerColumn, TextColumn
    from rich.table import Column, Table
    from rich.text import Text
    from rich.tree import Tree
    from rich import box
except ImportError:
    _missing.append("rich")

try:
    from azure.identity import DefaultAzureCredential
    from azure.mgmt.resourcegraph import ResourceGraphClient
    from azure.mgmt.resourcegraph.models import (
        QueryRequest,
        QueryRequestOptions,
        ResultFormat,
    )
    from azure.core.exceptions import (
        ClientAuthenticationError,
        HttpResponseError,
        ServiceRequestError,
    )
except ImportError:
    _missing.extend(["azure-identity", "azure-mgmt-resourcegraph"])

if _missing:
    print(f"Missing packages: {', '.join(_missing)}")
    print(f"Fix:  pip install {' '.join(_missing)}")
    sys.exit(1)

# ── Globals ────────────────────────────────────────────────────────────────────
VERSION = "2.5.0"
console = Console()
err_con = Console(stderr=True, style="bold red")

# ── ARM type → Terraform azurerm resource (static best-effort mapping) ─────────
ARM_TO_TF: dict[str, str] = {
    # Compute
    "microsoft.compute/virtualmachines":                "azurerm_linux_virtual_machine",
    "microsoft.compute/virtualmachinescalesets":        "azurerm_linux_virtual_machine_scale_set",
    "microsoft.compute/disks":                          "azurerm_managed_disk",
    "microsoft.compute/snapshots":                      "azurerm_snapshot",
    "microsoft.compute/images":                         "azurerm_image",
    "microsoft.compute/galleries":                      "azurerm_shared_image_gallery",
    "microsoft.compute/galleries/images":               "azurerm_shared_image",
    "microsoft.compute/availabilitysets":               "azurerm_availability_set",
    "microsoft.compute/proximityplacementgroups":       "azurerm_proximity_placement_group",
    "microsoft.compute/capacityreservationgroups":      "azurerm_capacity_reservation_group",
    # Networking
    "microsoft.network/virtualnetworks":                "azurerm_virtual_network",
    "microsoft.network/subnets":                        "azurerm_subnet",
    "microsoft.network/networksecuritygroups":          "azurerm_network_security_group",
    "microsoft.network/publicipaddresses":              "azurerm_public_ip",
    "microsoft.network/publicipprefixes":               "azurerm_public_ip_prefix",
    "microsoft.network/networkinterfaces":              "azurerm_network_interface",
    "microsoft.network/loadbalancers":                  "azurerm_lb",
    "microsoft.network/applicationgateways":            "azurerm_application_gateway",
    "microsoft.network/applicationsecuritygroups":      "azurerm_application_security_group",
    "microsoft.network/routetables":                    "azurerm_route_table",
    "microsoft.network/privateendpoints":               "azurerm_private_endpoint",
    "microsoft.network/privatednszones":                "azurerm_private_dns_zone",
    "microsoft.network/dnszones":                       "azurerm_dns_zone",
    "microsoft.network/virtualnetworkgateways":         "azurerm_virtual_network_gateway",
    "microsoft.network/localnetworkgateways":           "azurerm_local_network_gateway",
    "microsoft.network/connections":                    "azurerm_virtual_network_gateway_connection",
    "microsoft.network/expressroutecircuits":           "azurerm_express_route_circuit",
    "microsoft.network/firewalls":                      "azurerm_firewall",
    "microsoft.network/firewallpolicies":               "azurerm_firewall_policy",
    "microsoft.network/bastionhosts":                   "azurerm_bastion_host",
    "microsoft.network/natgateways":                    "azurerm_nat_gateway",
    "microsoft.network/ddosprotectionplans":            "azurerm_network_ddos_protection_plan",
    "microsoft.network/trafficmanagerprofiles":         "azurerm_traffic_manager_profile",
    "microsoft.network/frontdoors":                     "azurerm_frontdoor",
    "microsoft.cdn/profiles":                           "azurerm_cdn_profile",
    "microsoft.cdn/profiles/endpoints":                 "azurerm_cdn_endpoint",
    # Storage
    "microsoft.storage/storageaccounts":                "azurerm_storage_account",
    # Key Vault & Identity
    "microsoft.keyvault/vaults":                        "azurerm_key_vault",
    "microsoft.managedidentity/userassignedidentities": "azurerm_user_assigned_identity",
    # Containers
    "microsoft.containerservice/managedclusters":       "azurerm_kubernetes_cluster",
    "microsoft.containerregistry/registries":           "azurerm_container_registry",
    "microsoft.containerinstance/containergroups":      "azurerm_container_group",
    "microsoft.app/containerapps":                      "azurerm_container_app",
    "microsoft.app/managedenvironments":                "azurerm_container_app_environment",
    # Web / App Service
    "microsoft.web/sites":                              "azurerm_linux_web_app",
    "microsoft.web/serverfarms":                        "azurerm_service_plan",
    "microsoft.web/staticwebapps":                      "azurerm_static_web_app",
    # Databases
    "microsoft.sql/servers":                            "azurerm_mssql_server",
    "microsoft.sql/servers/databases":                  "azurerm_mssql_database",
    "microsoft.sql/servers/elasticpools":               "azurerm_mssql_elasticpool",
    "microsoft.dbforpostgresql/flexibleservers":        "azurerm_postgresql_flexible_server",
    "microsoft.dbformysql/flexibleservers":             "azurerm_mysql_flexible_server",
    "microsoft.dbformariadb/servers":                   "azurerm_mariadb_server",
    "microsoft.documentdb/databaseaccounts":            "azurerm_cosmosdb_account",
    "microsoft.cache/redis":                            "azurerm_redis_cache",
    "microsoft.cache/redisenterprise":                  "azurerm_redis_enterprise_cluster",
    # Messaging / Integration
    "microsoft.servicebus/namespaces":                  "azurerm_servicebus_namespace",
    "microsoft.eventhub/namespaces":                    "azurerm_eventhub_namespace",
    "microsoft.eventgrid/topics":                       "azurerm_eventgrid_topic",
    "microsoft.eventgrid/eventsubscriptions":           "azurerm_eventgrid_event_subscription",
    "microsoft.notificationhubs/namespaces":            "azurerm_notification_hub_namespace",
    "microsoft.signalrservice/signalr":                 "azurerm_signalr_service",
    "microsoft.logic/workflows":                        "azurerm_logic_app_workflow",
    # API Management
    "microsoft.apimanagement/service":                  "azurerm_api_management",
    # Monitoring & Insights
    "microsoft.insights/components":                    "azurerm_application_insights",
    "microsoft.insights/actiongroups":                  "azurerm_monitor_action_group",
    "microsoft.insights/activitylogalerts":             "azurerm_monitor_activity_log_alert",
    "microsoft.insights/metricalerts":                  "azurerm_monitor_metric_alert",
    "microsoft.insights/scheduledqueryrules":           "azurerm_monitor_scheduled_query_rules_alert_v2",
    "microsoft.insights/workbooks":                     "azurerm_application_insights_workbook",
    "microsoft.insights/datacollectionrules":           "azurerm_monitor_data_collection_rule",
    "microsoft.monitor/accounts":                       "azurerm_monitor_workspace",
    "microsoft.dashboard/grafana":                      "azurerm_dashboard_grafana",
    "microsoft.operationalinsights/workspaces":         "azurerm_log_analytics_workspace",
    "microsoft.alertsmanagement/actionrules":           "azurerm_monitor_alert_processing_rule_suppression",
    # Data & Analytics
    "microsoft.datafactory/factories":                  "azurerm_data_factory",
    "microsoft.synapse/workspaces":                     "azurerm_synapse_workspace",
    "microsoft.databricks/workspaces":                  "azurerm_databricks_workspace",
    "microsoft.kusto/clusters":                         "azurerm_kusto_cluster",
    "microsoft.streamanalytics/streamingjobs":          "azurerm_stream_analytics_job",
    "microsoft.hdinsight/clusters":                     "azurerm_hdinsight_hadoop_cluster",
    # AI & Cognitive
    "microsoft.cognitiveservices/accounts":             "azurerm_cognitive_account",
    "microsoft.machinelearningservices/workspaces":     "azurerm_machine_learning_workspace",
    "microsoft.search/searchservices":                  "azurerm_search_service",
    "microsoft.botservice/botservices":                 "azurerm_bot_service_azure_bot",
    # DevOps & Management
    "microsoft.automation/automationaccounts":          "azurerm_automation_account",
    "microsoft.recoveryservices/vaults":                "azurerm_recovery_services_vault",
    "microsoft.batch/batchaccounts":                    "azurerm_batch_account",
    "microsoft.resources/resourcegroups":               "azurerm_resource_group",
    "microsoft.authorization/roleassignments":          "azurerm_role_assignment",
    "microsoft.authorization/policydefinitions":        "azurerm_policy_definition",
    "microsoft.authorization/policyassignments":        "azurerm_resource_policy_assignment",
    # IoT
    "microsoft.devices/iothubs":                        "azurerm_iothub",
    "microsoft.devices/provisioningservices":           "azurerm_iothub_dps",
    # Kubernetes (Arc)
    "microsoft.kubernetes/connectedclusters":           "azurerm_arc_kubernetes_cluster",
}


def _kql_safe(value: str, param: str) -> str:
    """Reject values that could break KQL string literals (single-quote injection)."""
    if "'" in value or "\\" in value:
        err_con.print(
            f"[red]Invalid value for {param}:[/red] must not contain [bold]'[/bold] or [bold]\\\\[/bold]"
        )
        raise typer.Exit(1)
    return value

app = typer.Typer(
    name="az-inventory",
    help=(
        "[bold cyan]az-inventory[/bold cyan] — Azure Resource Hierarchy & Inventory CLI\n\n"
        "[dim]Powered by Azure Resource Graph (KQL).  All operations are read-only.[/dim]"
    ),
    rich_markup_mode="rich",
    add_completion=True,
    no_args_is_help=True,
)

# ── Azure client (lazy singleton, DefaultAzureCredential covers az login /
#    managed identity / env vars / workload identity automatically) ─────────────
_client: Optional[ResourceGraphClient] = None


def _get_client() -> ResourceGraphClient:
    global _client
    if _client is None:
        try:
            _client = ResourceGraphClient(DefaultAzureCredential())
        except ClientAuthenticationError as exc:
            err_con.print(f"Authentication failed: {exc}")
            err_con.print("Run [bold]az login[/bold] or set AZURE_* env vars.")
            raise typer.Exit(1)
    return _client


# ── Core: paginated Resource Graph query ──────────────────────────────────────
def graph(
    kql: str,
    *,
    management_groups: Optional[list[str]] = None,
    label: str = "Querying Resource Graph…",
    max_pages: int = 200,
) -> list[dict[str, Any]]:
    """
    Execute a KQL query against Azure Resource Graph with automatic pagination.

    Scope behaviour
    ───────────────
    • management_groups=None/[]  →  queries against all accessible subscriptions
      (Resource Graph discovers them from the credential automatically).
    • management_groups=["LandingZones"]  →  fans out across the entire MG subtree
      (requires MG-scope Reader on that group).

    Why KQL / Resource Graph?
      • One API call fans out across all subscriptions (or an entire MG subtree).
      • Server-side filter / group / aggregate → minimal payload.
      • Up to 1,000 rows per page; we loop until the skip_token is exhausted.
    """
    client = _get_client()
    results: list[dict[str, Any]] = []
    skip_token: Optional[str] = None
    page = 0

    with Progress(
        SpinnerColumn(),
        TextColumn(f"[cyan]{label}[/]"),
        transient=True,
        console=console,
    ) as prog:
        prog.add_task("", total=None)

        while True:
            options = QueryRequestOptions(
                result_format=ResultFormat.OBJECT_ARRAY,
                top=1000,
                skip_token=skip_token,
            )
            # Pass management_groups only when explicitly scoped; otherwise let
            # Resource Graph use the credential's accessible subscriptions.
            request = QueryRequest(
                query=kql,
                management_groups=management_groups if management_groups else [],
                options=options,
            )
            try:
                resp = client.resources(request)
            except HttpResponseError as exc:
                err_con.print(f"Resource Graph error: {exc.message}")
                raise typer.Exit(1)
            except ServiceRequestError as exc:
                err_con.print(f"Network error: {exc}")
                raise typer.Exit(1)

            if resp.data:
                results.extend(resp.data)

            skip_token = resp.skip_token
            if not skip_token:
                break

            page += 1
            if page >= max_pages:
                console.print(
                    f"[yellow]⚠  Pagination limit reached ({max_pages * 1000:,} rows). "
                    "For full data use --csv; for counts use --summary or --count.[/]"
                )
                break

    return results


# ── MG hierarchy reconstruction from subscription ancestor chains ──────────────
def _build_mg_tree_from_subs(
    mg_filter: Optional[str] = None,
) -> tuple[dict[str, dict], dict[str, list[str]], dict[str, list[dict]]]:
    """
    Reconstruct the full MG hierarchy without requiring MG-scope access.

    Each subscription carries a 'managementGroupAncestorsChain' array
    (bottom-up: immediate parent → tenant root).  We collect every unique MG
    node from all subscriptions we can see, then build parent→children maps
    entirely in memory — zero extra API calls.

    Returns
    -------
    mg_nodes    : {name → {name, displayName}}
    mg_children : {parent_name → [child_names]}
    subs_by_mg  : {immediate_parent_name → [subscription dicts]}
    """
    kql = """
        resourcecontainers
        | where type == 'microsoft.resources/subscriptions'
        | project
            subscriptionId,
            name      = name,
            state     = tostring(properties.state),
            ancestors = properties.managementGroupAncestorsChain
        | order by name asc
    """
    mg_kwarg = [mg_filter] if mg_filter else None
    subs = graph(kql, management_groups=mg_kwarg,
                 label="Reconstructing MG hierarchy from subscriptions…")

    mg_nodes: dict[str, dict]       = {}
    mg_children: dict[str, list]    = {}
    subs_by_mg: dict[str, list]     = {}

    for sub in subs:
        ancestors: list[dict] = sub.get("ancestors") or []

        # ancestors[0] = immediate MG parent, ancestors[-1] = tenant root
        for i, mg in enumerate(ancestors):
            name = mg.get("name", "")
            if name and name not in mg_nodes:
                mg_nodes[name] = {
                    "name":        name,
                    "displayName": mg.get("displayName", name),
                }
            parent_name = ancestors[i + 1].get("name", "") if i + 1 < len(ancestors) else None
            if parent_name and name not in mg_children.get(parent_name, []):
                mg_children.setdefault(parent_name, []).append(name)

        # Attach subscription to its immediate parent MG
        if ancestors:
            immediate = ancestors[0].get("name", "")
            subs_by_mg.setdefault(immediate, []).append(sub)

    return mg_nodes, mg_children, subs_by_mg


# ── Shared display helpers ─────────────────────────────────────────────────────

def _trunc(s: str, n: int) -> str:
    """Truncate to n chars, appending … when clipped."""
    return s[: n - 1] + "…" if len(s) > n else s


def _state_style(state: str) -> str:
    return {"Enabled": "green", "Succeeded": "green",
            "Disabled": "red",  "Warned": "yellow"}.get(state, "yellow")


def _get_sub_names(
    management_groups: Optional[list[str]] = None,
) -> dict[str, str]:
    """Return {subscriptionId: displayName} map for subscriptions in scope."""
    rows = graph(
        "resourcecontainers"
        "\n| where type == 'microsoft.resources/subscriptions'"
        "\n| project subscriptionId, name",
        management_groups=management_groups,
        label="Fetching subscription names…",
    )
    return {r["subscriptionId"]: r["name"] for r in rows}


def _get_type_api_versions(resource_types: list[str]) -> dict[str, str]:
    """
    Return {resource_type_lower: latest_stable_api_version} by calling
    the ARM providers REST endpoint for each unique namespace in parallel.

    Uses only azure-identity (already a dep) and Python stdlib urllib/json.
    Falls back gracefully — missing namespaces simply get an empty string.
    """
    namespaces = {t.split("/")[0].lower() for t in resource_types if "/" in t}
    if not namespaces:
        return {}

    try:
        token = DefaultAzureCredential().get_token(
            "https://management.azure.com/.default"
        ).token
    except Exception:
        return {}

    def _fetch(ns: str) -> dict[str, str]:
        url = f"https://management.azure.com/providers/{ns}?api-version=2021-04-01"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read())
            result: dict[str, str] = {}
            for rt in data.get("resourceTypes", []):
                key = f"{ns}/{rt['resourceType']}".lower()
                versions: list[str] = rt.get("apiVersions", [])
                stable = [v for v in versions if "preview" not in v.lower()]
                result[key] = stable[0] if stable else (versions[0] if versions else "")
            return result
        except Exception:
            return {}

    out: dict[str, str] = {}
    with Progress(
        SpinnerColumn(),
        TextColumn("[cyan]Fetching ARM API versions…[/]"),
        transient=True, console=console,
    ) as prog:
        prog.add_task("", total=None)
        with ThreadPoolExecutor(max_workers=8) as ex:
            for r in ex.map(_fetch, namespaces):
                out.update(r)
    return out


def _rule(title: str) -> None:
    console.print()
    console.rule(f"[bold cyan]{title}[/bold cyan]")
    console.print()


def _csv_write(rows: list[dict], fields: list[str]) -> None:
    w = csv.DictWriter(sys.stdout, fieldnames=fields,
                       extrasaction="ignore", lineterminator="\n")
    w.writeheader()
    w.writerows(rows)


# =============================================================================
#  COMMAND: mg-tree
# =============================================================================
@app.command("mg-tree")
def cmd_mg_tree(
    show_subs: bool = Option(
        True, "--show-subs/--no-subs", "-s",
        help="Show subscriptions under each MG  (default: on).",
    ),
    root: Optional[str] = Option(
        None, "--root",
        help="Start tree from a specific MG name/ID  (e.g. LandingZones).",
    ),
    mg_scope: Optional[str] = Option(
        None, "--mg",
        help="Scope to subscriptions under this MG  (used when you have MG-scope Reader).",
    ),
) -> None:
    """[bold yellow]◈[/]  Management group hierarchy — tree view (Name · Type · ID).

    [dim]Reconstructs the full MG tree from subscription ancestor metadata —
    no tenant-scope Reader role required.[/dim]
    """
    _rule("Azure Management Group Hierarchy")

    # Single KQL call — subscriptions carry full ancestor chain
    mg_nodes, mg_children, subs_by_mg = _build_mg_tree_from_subs(mg_scope)

    if not mg_nodes:
        console.print("[yellow]⚠  No management groups found.[/]")
        console.print("    Run [bold]python az_inventory.py diag[/bold] to check auth & scope.")
        return

    # All MG names that appear as a child of another MG
    all_children: set[str] = {c for children in mg_children.values() for c in children}

    if root:
        root_ids = [root] if root in mg_nodes else []
        if not root_ids:
            console.print(f"[red]MG '{root}' not found in visible hierarchy.[/]")
            return
    else:
        # Roots = MGs that are not a child of any other MG we can see
        root_ids = sorted(
            [n for n in mg_nodes if n not in all_children],
            key=lambda n: mg_nodes[n].get("displayName", n),
        )

    total_subs = sum(len(v) for v in subs_by_mg.values())

    # ── Build Rich Tree (all in-memory — zero extra API calls) ────────────────
    tree = Tree(
        Text.assemble(("◈ ", "bold orange3"), ("Azure", "bold white"),
                      ("  Management Group Hierarchy", "dim")),
        guide_style="dim",
    )

    def _add_nodes(parent_branch: Tree, ids: list[str]) -> None:
        for nid in sorted(ids, key=lambda n: mg_nodes.get(n, {}).get("displayName", n)):
            node   = mg_nodes.get(nid, {"name": nid, "displayName": nid})
            dname  = node.get("displayName", nid)
            label  = Text.assemble(
                ("◈ ", "bold orange3"),
                (_trunc(dname, 50), "bold white"),
                ("   Management group", "dim cyan"),
                (f"   {nid}", "dim"),
            )
            branch = parent_branch.add(label)
            _add_nodes(branch, mg_children.get(nid, []))

            if show_subs:
                for sub in sorted(subs_by_mg.get(nid, []),
                                   key=lambda s: s.get("name", "")):
                    sc = _state_style(sub.get("state", ""))
                    sub_label = Text.assemble(
                        ("⚷ ", "bold yellow"),
                        (_trunc(sub.get("name", ""), 50), "yellow"),
                        ("   Subscription", f"dim {sc}"),
                        (f"   {sub['subscriptionId']}", "dim"),
                    )
                    branch.add(sub_label)

    _add_nodes(tree, root_ids)
    console.print(tree)
    console.print()
    console.print(f"  Management groups : [bold]{len(mg_nodes)}[/]")
    console.print(f"  Subscriptions     : [bold]{total_subs}[/]")
    console.print()


# =============================================================================
#  COMMAND: subs
# =============================================================================
@app.command("subs")
def cmd_subs(
    mg: Optional[str] = Option(
        None, "--mg",
        help="Scope to subscriptions under a management group.",
    ),
    state_filter: Optional[str] = Option(
        None, "--state",
        help="Filter by state: Enabled | Disabled | Warned",
        metavar="STATE",
    ),
    csv_out: bool = Option(False, "--csv", help="Output as CSV."),
) -> None:
    """[bold yellow]⚷[/]  List subscriptions — scoped to an MG or all accessible."""

    title = f"Subscriptions under MG: {mg}" if mg else "All Azure Subscriptions"
    _rule(title)

    rows = graph(
        """
        resourcecontainers
        | where type == 'microsoft.resources/subscriptions'
        | project
            name         = name,
            subscriptionId,
            state        = tostring(properties.state),
            tenantId     = tostring(tenantId),
            parentMgName = tostring(
                properties.managementGroupAncestorsChain[0].displayName),
            parentMgId   = tostring(
                properties.managementGroupAncestorsChain[0].name)
        | order by name asc
        """,
        management_groups=[mg] if mg else None,
    )

    if state_filter:
        rows = [r for r in rows if r.get("state", "").lower() == state_filter.lower()]

    if not rows:
        console.print("[yellow]⚠  No subscriptions found.[/]")
        return

    if csv_out:
        _csv_write(rows, ["name", "subscriptionId", "state",
                          "tenantId", "parentMgName"])
        return

    tbl = Table(
        Column("#",               style="dim",         width=4),
        Column("Name",            style="bold yellow", min_width=35, max_width=45),
        Column("Subscription ID", style="dim",         min_width=36, max_width=38),
        Column("State",                                min_width=10),
        Column("Parent MG",       style="dim",         min_width=25),
        box=box.SIMPLE_HEAD, show_edge=False,
    )
    for i, r in enumerate(rows, 1):
        s = r.get("state", "")
        tbl.add_row(
            str(i),
            _trunc(r["name"], 44),
            r["subscriptionId"],
            Text(s, style=_state_style(s)),
            _trunc(r.get("parentMgName") or "-", 35),
        )

    console.print(tbl)
    console.print(f"  Total: [bold]{len(rows)}[/] subscription(s)\n")


# =============================================================================
#  COMMAND: rgs
# =============================================================================
@app.command("rgs")
def cmd_rgs(
    sub: Optional[str]      = Option(None, "--sub",      help="Filter by subscription ID."),
    mg:  Optional[str]      = Option(None, "--mg",       help="Scope to an MG subtree."),
    location: Optional[str] = Option(None, "--location", help="Filter by Azure region."),
    csv_out: bool           = Option(False, "--csv",     help="Output as CSV."),
) -> None:
    """[bold blue]⊞[/]  List resource groups — cross-subscription by default."""

    parts = ["All Resource Groups"]
    if sub:      parts.append(f"Sub: {sub}")
    if mg:       parts.append(f"MG: {mg}")
    if location: parts.append(f"Location: {location}")
    _rule(" │ ".join(parts))

    # KQL filters applied server-side — efficient even at scale
    kql = "resourcecontainers\n| where type == 'microsoft.resources/subscriptions/resourcegroups'"
    if sub:      kql += f"\n| where subscriptionId =~ '{_kql_safe(sub, '--sub')}'"
    if location: kql += f"\n| where location =~ '{_kql_safe(location, '--location')}'"
    kql += (
        "\n| project name, location, subscriptionId,"
        "\n    state = tostring(properties.provisioningState)"
        "\n| order by name asc"
    )

    rows = graph(kql, management_groups=[mg] if mg else None)

    if not rows:
        console.print("[yellow]⚠  No resource groups found.[/]")
        return

    if csv_out:
        _csv_write(rows, ["name", "location", "subscriptionId", "state"])
        return

    tbl = Table(
        Column("#",               style="dim",        width=4),
        Column("Resource Group",  style="bold blue",  min_width=35, max_width=42),
        Column("Location",        style="cyan",       min_width=14),
        Column("Subscription ID", style="dim",        min_width=36, max_width=38),
        Column("State",                               min_width=10),
        box=box.SIMPLE_HEAD, show_edge=False,
    )
    for i, r in enumerate(rows, 1):
        s = r.get("state", "Succeeded")
        tbl.add_row(
            str(i),
            _trunc(r["name"], 40),
            r["location"],
            r["subscriptionId"],
            Text(s, style=_state_style(s)),
        )

    console.print(tbl)
    console.print(f"  Total: [bold]{len(rows)}[/] resource group(s)\n")


# =============================================================================
#  COMMAND: res
# =============================================================================
@app.command("res")
def cmd_res(
    sub:     Optional[str] = Option(None, "--sub",     help="Filter by subscription ID."),
    rg:      Optional[str] = Option(None, "--rg",      help="Filter by resource group."),
    rtype:   Optional[str] = Option(None, "--type",    help="Filter by resource type.",
                                    metavar="TYPE"),
    mg:      Optional[str] = Option(None, "--mg",      help="Scope to MG subtree."),
    grouped: bool          = Option(False, "--grouped", help="Group output by resource type."),
    summary: bool          = Option(False, "--summary",
                                    help="Type → count aggregation  "
                                         "(single KQL summarize, minimal payload)."),
    count:   bool          = Option(False, "--count",
                                    help="Resource group → count aggregation  "
                                         "(complements --summary; also a single KQL summarize)."),
    csv_out: bool          = Option(False, "--csv",    help="CSV output for export / piping."),
    limit:   int           = Option(1000, "--limit",
                                    help=(
                                        "Max rows returned for flat display (default: 1000). "
                                        "Ignored for --summary / --count / --grouped / --csv."
                                    )),
    long:    bool          = Option(False, "--long", "-l",
                                    help="Long listing: full untruncated names and subscription ID."),
    api_ver: bool          = Option(False, "--api-version",
                                    help=(
                                        "Show the latest stable ARM REST API version for each "
                                        "resource TYPE (fetched from the ARM providers endpoint). "
                                        "Appears as a column in flat/summary views and inline in "
                                        "grouped section headers. "
                                        "Use with --csv to add an 'apiVersion' field; combine "
                                        "with the 'id' column to form the full ARM endpoint: "
                                        "https://management.azure.com{id}?api-version={ver}"
                                    )),
    terraform: bool        = Option(False, "--terraform", "--tf",
                                    help=(
                                        "Show the equivalent Terraform azurerm resource type for "
                                        "each resource (static mapping, ~100 types covered). "
                                        "Shown as a column in flat/summary, inline in grouped "
                                        "section headers, and as 'terraformResource' in --csv."
                                    )),
) -> None:
    """[bold]◻[/]  List resources — all filters applied server-side in KQL."""

    parts = ["Azure Resources"]
    if sub:   parts.append(f"Sub: {sub}")
    if rg:    parts.append(f"RG: {rg}")
    if rtype: parts.append(f"Type: {rtype}")
    if mg:    parts.append(f"MG: {mg}")
    _rule(" │ ".join(parts))

    # Bug 4: warn when --grouped is silently overridden
    if grouped and (summary or count):
        console.print("[yellow]⚠  --grouped is ignored when --summary or --count is active.[/]")

    # --grouped fetches all rows then groups client-side; | take N would truncate
    # mid-type and produce wrong per-type counts, so bypass the limit cap.
    is_limited_mode = not (summary or count or csv_out or grouped)
    if is_limited_mode:
        console.print(
            f"[dim]Showing top {limit} resources. Use --limit N, --summary, or --csv for more.[/dim]"
        )
        if not any([sub, rg, rtype, mg]):
            console.print(
                f"[yellow]⚠  No filters applied — results capped at {limit}. "
                "Use --sub / --rg / --mg to narrow scope.[/]"
            )
    elif grouped and not any([sub, rg, rtype, mg]):
        console.print(
            "[yellow]⚠  No filters applied — fetching all resources for grouping. "
            "Use --sub / --rg / --mg to narrow scope.[/]"
        )

    # Build KQL — every predicate pushed to the server
    conds: list[str] = []
    if sub:   conds.append(f"subscriptionId =~ '{_kql_safe(sub,   '--sub')}'")
    if rg:    conds.append(f"resourceGroup  =~ '{_kql_safe(rg,    '--rg')}'")
    if rtype: conds.append(f"type           =~ '{_kql_safe(rtype, '--type')}'")

    kql = "resources"
    if conds:
        kql += "\n| where " + "\n    and ".join(conds)

    if summary:
        # Single aggregation — returns only type+count regardless of scale
        kql += "\n| summarize Count=count() by type\n| order by Count desc"
    elif count:
        # Single aggregation — count per resource group (complementary to --summary)
        kql += (
            "\n| summarize Count=count() by resourceGroup, subscriptionId"
            "\n| order by Count desc, resourceGroup asc"
        )
    elif grouped:
        # Grouped: fetch ALL rows — | take N would truncate mid-type and produce
        # wrong per-type counts. Scope with --mg / --sub / --rg instead.
        kql += (
            "\n| project name, type, resourceGroup, location, subscriptionId, id"
            "\n| order by type asc, name asc"
        )
    else:
        # Flat display: server-side cap keeps the response small
        kql += (
            "\n| project name, type, resourceGroup, location, subscriptionId, id"
            "\n| order by type asc, name asc"
            f"\n| take {limit}"
        )

    mg_scope = [mg] if mg else None
    rows = graph(kql, management_groups=mg_scope)

    # Fetch subscription display names for grouped/count views
    sub_names: dict[str, str] = {}
    if grouped or count:
        sub_names = _get_sub_names(management_groups=mg_scope)

    # Fetch ARM API versions when requested (works for all non-aggregated views)
    api_versions: dict[str, str] = {}
    if api_ver and rows and not count:
        types = list({r["type"] for r in rows if "type" in r})
        api_versions = _get_type_api_versions(types)

    if not rows:
        console.print("[yellow]⚠  No resources found matching the given filters.[/]")
        return

    if summary:
        if csv_out:
            _csv_write(rows, ["type", "Count"])
        else:
            _print_summary(rows, api_versions=api_versions, terraform=terraform)
    elif count:
        if csv_out:
            _csv_write(rows, ["resourceGroup", "subscriptionId", "Count"])
        else:
            _print_count(rows, sub_names, long=long)
    elif csv_out:
        fields = ["name", "type", "resourceGroup", "location", "subscriptionId", "id"]
        if api_ver and api_versions:
            for r in rows:
                r["apiVersion"] = api_versions.get(r["type"].lower(), "")
            fields.append("apiVersion")
        if terraform:
            for r in rows:
                r["terraformResource"] = ARM_TO_TF.get(r["type"].lower(), "")
            fields.append("terraformResource")
        _csv_write(rows, fields)
    elif grouped:
        _print_grouped(rows, sub_names, long=long, api_versions=api_versions, terraform=terraform)
    else:
        _print_flat(rows, long=long, api_versions=api_versions, terraform=terraform)

    if not summary and not count and not grouped:
        console.print(f"  Total: [bold]{len(rows)}[/] resource(s)\n")


# ── res output renderers ───────────────────────────────────────────────────────

def _print_summary(rows: list[dict], api_versions: dict[str, str] | None = None,
                   terraform: bool = False) -> None:
    """Type → count table (result of a KQL `summarize` — tiny payload)."""
    cols = [
        Column("Resource Type", style="magenta", min_width=55),
        Column("Count",         style="bold white", justify="right"),
    ]
    if api_versions:
        cols.append(Column("API Version", style="dim green", min_width=10))
    if terraform:
        cols.append(Column("TF Resource", style="yellow", min_width=30))
    tbl = Table(*cols, box=box.SIMPLE_HEAD, show_edge=False)
    total = 0
    for r in rows:
        row_data = [r["type"], str(r["Count"])]
        if api_versions:
            row_data.append(api_versions.get(r["type"].lower(), ""))
        if terraform:
            row_data.append(ARM_TO_TF.get(r["type"].lower(), "—"))
        tbl.add_row(*row_data)
        total += r["Count"]
    console.print(tbl)
    console.print(f"  Types: [bold]{len(rows)}[/]  ·  Total resources: [bold]{total}[/]\n")


def _print_count(rows: list[dict], sub_names: dict[str, str] | None = None,
                 long: bool = False) -> None:
    """Resource group → count table (result of a KQL `summarize` — tiny payload)."""
    rg_col = (
        Column("Resource Group", style="blue", min_width=26, no_wrap=True)
        if long else
        Column("Resource Group", style="blue", min_width=26, max_width=36, no_wrap=True)
    )
    tbl = Table(
        rg_col,
        Column("Subscription", style="dim", min_width=28, max_width=40, no_wrap=True),
        Column("Count",        style="bold white", justify="right"),
        box=box.SIMPLE_HEAD, show_edge=False,
    )
    total = 0
    for r in rows:
        sub_id   = r["subscriptionId"]
        sub_disp = (sub_names or {}).get(sub_id, "")
        if long:
            if sub_disp:
                sub_cell = Text(sub_disp)
                sub_cell.append(f" ({sub_id})", style="dim")
            else:
                sub_cell = Text(sub_id, style="dim")
            rg_val = r["resourceGroup"]
        else:
            if sub_disp:
                sub_cell = Text(sub_disp)
                sub_cell.append(f" ({sub_id[-8:]})", style="dim")
            else:
                sub_cell = Text(sub_id, style="dim")
            rg_val = _trunc(r["resourceGroup"], 35)
        tbl.add_row(rg_val, sub_cell, str(r["Count"]))
        total += r["Count"]
    console.print(tbl)
    console.print(f"  Groups: [bold]{len(rows)}[/]  ·  Total resources: [bold]{total}[/]\n")


def _print_flat(rows: list[dict], long: bool = False,
                api_versions: dict[str, str] | None = None,
                terraform: bool = False) -> None:
    num_width = max(4, len(str(len(rows))))
    if long:
        name_col = Column("Name",           style="white",   min_width=32)
        type_col = Column("Type",           style="magenta", min_width=45)
        rg_col   = Column("Resource Group", style="blue",    min_width=18, no_wrap=True)
    else:
        name_col = Column("Name",           style="white",   min_width=32, max_width=38)
        type_col = Column("Type",           style="magenta", min_width=35, max_width=42)
        rg_col   = Column("Resource Group", style="blue",    min_width=18, max_width=28, no_wrap=True)
    cols = [
        Column("#", style="dim", width=num_width),
        name_col, type_col, rg_col,
        Column("Location", style="cyan", min_width=12),
    ]
    if long:
        cols.append(Column("Subscription ID", style="dim", min_width=36))
    if api_versions:
        cols.append(Column("API Version", style="dim green", min_width=10))
    if terraform:
        cols.append(Column("TF Resource", style="yellow", min_width=30))
    tbl = Table(*cols, box=box.SIMPLE_HEAD, show_edge=False)
    for i, r in enumerate(rows, 1):
        name  = r["name"]           if long else _trunc(r["name"],          37)
        rtype = r["type"]           if long else _trunc(r["type"],          41)
        rg    = r["resourceGroup"]  if long else _trunc(r["resourceGroup"], 27)
        row_data = [str(i), name, rtype, rg, r["location"]]
        if long:
            row_data.append(r.get("subscriptionId", ""))
        if api_versions:
            row_data.append(api_versions.get(r["type"].lower(), ""))
        if terraform:
            row_data.append(ARM_TO_TF.get(r["type"].lower(), "—"))
        tbl.add_row(*row_data)
    console.print(tbl)
    console.print()


def _print_grouped(rows: list[dict], sub_names: dict[str, str] | None = None,
                   long: bool = False,
                   api_versions: dict[str, str] | None = None,
                   terraform: bool = False) -> None:
    """Resources bucketed by type — data already fetched, zero extra API calls."""
    key_fn = lambda r: r["type"]
    grouped_rows = groupby(sorted(rows, key=key_fn), key=key_fn)

    type_count = 0
    for rtype, group in grouped_rows:
        items = list(group)
        type_count += 1

        api_ver_str = (api_versions or {}).get(rtype.lower(), "")
        api_ver_seg = f"  [dim green]{api_ver_str}[/dim green]" if api_ver_str else ""
        tf_str      = ARM_TO_TF.get(rtype.lower(), "") if terraform else ""
        tf_seg      = f"  [yellow]{tf_str}[/yellow]" if tf_str else ""

        console.print()
        console.print(
            f"  [bold magenta]▶ {rtype}[/bold magenta]"
            f"{api_ver_seg}"
            f"{tf_seg}"
            f"  [dim]{len(items)} resource(s)[/dim]"
        )
        console.rule(style="dim")

        if long:
            name_col = Column("Name",           style="white", min_width=32)
            rg_col   = Column("Resource Group", style="blue",  min_width=22, no_wrap=True)
            sub_col  = Column("Subscription",   style="dim",   min_width=36)
        else:
            name_col = Column("Name",           style="white", min_width=32, max_width=40, no_wrap=True)
            rg_col   = Column("Resource Group", style="blue",  min_width=22, max_width=32, no_wrap=True)
            sub_col  = Column("Subscription",   style="dim",   min_width=28, max_width=40, no_wrap=True)

        tbl = Table(
            name_col, rg_col,
            Column("Location", style="cyan", min_width=12),
            sub_col,
            box=box.SIMPLE_HEAD, show_edge=False, padding=(0, 1),
        )
        for r in items:
            sub_id   = r["subscriptionId"]
            sub_disp = (sub_names or {}).get(sub_id, "")
            if long:
                if sub_disp:
                    sub_cell = Text(sub_disp)
                    sub_cell.append(f" ({sub_id})", style="dim")
                else:
                    sub_cell = Text(sub_id, style="dim")
                name_val = r["name"]
                rg_val   = r["resourceGroup"]
            else:
                if sub_disp:
                    sub_cell = Text(sub_disp)
                    sub_cell.append(f" ({sub_id[-8:]})", style="dim")
                else:
                    sub_cell = Text(sub_id, style="dim")
                name_val = _trunc(r["name"],          39)
                rg_val   = _trunc(r["resourceGroup"], 31)
            tbl.add_row(name_val, rg_val, r["location"], sub_cell)
        console.print(tbl)

    console.print(f"\n  Resource types: [bold]{type_count}[/]  ·  Total: [bold]{len(rows)}[/] resource(s)")


# =============================================================================
#  COMMAND: diag
# =============================================================================
@app.command("diag")
def cmd_diag() -> None:
    """[dim]🩺[/]  Diagnose auth, accessible subscriptions, and Resource Graph connectivity."""

    _rule("az-inventory — Diagnostics")

    # ── 1. Credential check ────────────────────────────────────────────────────
    console.print("[bold]1. Credential[/bold]")
    try:
        cred = DefaultAzureCredential()
        tok  = cred.get_token("https://management.azure.com/.default")
        console.print(f"   [green]✔[/green]  Token acquired  (expires ~{tok.expires_on})")
    except Exception as exc:
        console.print(f"   [red]✖[/red]  {exc}")
        console.print("   Run [bold]az login[/bold] or set AZURE_CLIENT_ID / AZURE_TENANT_ID / AZURE_CLIENT_SECRET.")
        raise typer.Exit(1)

    # ── 2. Accessible subscriptions ────────────────────────────────────────────
    console.print("\n[bold]2. Accessible subscriptions via Resource Graph[/bold]")
    try:
        subs = graph(
            """
            resourcecontainers
            | where type == 'microsoft.resources/subscriptions'
            | project name = name, subscriptionId, state = tostring(properties.state)
            | order by name asc
            """,
            label="Listing subscriptions…",
        )
        tbl = Table(
            Column("Name",            style="yellow", min_width=35),
            Column("Subscription ID", style="dim",    min_width=36),
            Column("State",                           min_width=10),
            box=box.SIMPLE_HEAD, show_edge=False,
        )
        for s in subs:
            st = s.get("state", "")
            tbl.add_row(s.get("name", ""), s.get("subscriptionId", ""),
                        Text(st, style=_state_style(st)))
        console.print(tbl)
        console.print(f"   Total: [bold]{len(subs)}[/] subscription(s)")
    except Exception as exc:
        console.print(f"   [red]✖[/red]  {exc}")

    # ── 3. MG ancestor chain availability ─────────────────────────────────────
    console.print("\n[bold]3. MG hierarchy reconstruction (from ancestor chains)[/bold]")
    try:
        mg_nodes, mg_children, subs_by_mg = _build_mg_tree_from_subs()
        root_candidates = {
            n for n in mg_nodes
            if n not in {c for children in mg_children.values() for c in children}
        }
        console.print(f"   [green]✔[/green]  MG nodes visible : [bold]{len(mg_nodes)}[/]")
        console.print(f"   Root MG(s)       : {', '.join(sorted(root_candidates)) or 'none'}")
        console.print(f"   Subscriptions    : [bold]{sum(len(v) for v in subs_by_mg.values())}[/]")
    except Exception as exc:
        console.print(f"   [red]✖[/red]  {exc}")

    console.print()


# =============================================================================
#  COMMAND: version
# =============================================================================
@app.command("version")
def cmd_version() -> None:
    """Print version and exit."""
    console.print(f"az-inventory v[bold]{VERSION}[/bold]")


# =============================================================================
#  Entry point
# =============================================================================
if __name__ == "__main__":
    app()

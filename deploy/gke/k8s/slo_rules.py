"""Writes slo-rules.yaml: the objectives and alerts of deploy/local/slo-rules.yml as a Rules
resource for Google Cloud Managed Service for Prometheus, which evaluates them on GKE.

    uv run python deploy/gke/k8s/slo_rules.py
    uv run python deploy/gke/k8s/slo_rules.py --promtool DIR

Every rule's expression, duration and labels are copied as they are, so the cluster keeps the
same promises the local stack does (docs/slos.md). Two things differ:

- A Rules group must name its evaluation interval. A group without one locally is evaluated at
  the local Prometheus's global interval, so it gets that.
- Advice that names the Mac or Docker Compose is replaced with the same advice for the cluster.

Edit the rules in deploy/local/slo-rules.yml, then run this again. CI checks that the file in
the repository is what this writes. With --promtool, it also writes the resource's groups as a
plain rule file into DIR, beside the local tests (deploy/local/slo-rules.test.yml) with their
advice changed to match, so CI runs the same tests against what the cluster evaluates.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import yaml

HERE = Path(__file__).resolve().parent
LOCAL = HERE.parents[1] / "local"
OUT = HERE / "slo-rules.yaml"

# What to do, on the cluster, for the alerts whose local advice is about the Mac.
WHAT_TO_DO_ON_GKE = {
    "GatewayDown": (
        "Run deploy/gke/deploy.sh status, and `kubectl -n switchyard logs deploy/gateway`."
    ),
    "AvailabilityBudgetBurningFast": (
        "See which provider fails: switchyard_requests_total by provider and outcome in Cloud "
        "Monitoring's Metrics Explorer, and whether every target of a route is down."
    ),
    "GatewayOverheadSlow": (
        "Check the gateway pods' CPU (`kubectl -n switchyard top pods`) against their limits, "
        "and Postgres; the gateway's own work should take a few milliseconds."
    ),
    "RouteFallingBack": (
        "Its first provider is failing, and its answers are coming from the route's next target."
    ),
    "KeyBudgetSpent": (
        "GET /admin/ledger/summary shows the key's spend today; PATCH /admin/keys/<key_id> "
        "raises its daily budget if it should have more."
    ),
    "LedgerDroppingRecords": (
        "Postgres is down or too slow: `kubectl -n switchyard get pods -l "
        "app.kubernetes.io/name=postgres`, and its logs."
    ),
    "KeyStoreUnreachable": (
        "Check the Postgres pod. New and revoked keys take effect only once it is back."
    ),
}

HEADER = """\
# Written by slo_rules.py from deploy/local/slo-rules.yml: edit the rules there, then run
#   uv run python deploy/gke/k8s/slo_rules.py
#
# The objectives and alerts of docs/slos.md, evaluated by Google Cloud Managed Service for
# Prometheus. A Rules resource's queries see only this namespace's metrics. Alerts go to the
# managed Alertmanager, which sends them nowhere until it is given a receiver (docs/gke.md).
"""


class _Dumper(yaml.SafeDumper):
    """Multi-line expressions as YAML blocks, as they are written in the local file, and lists
    indented under their keys."""

    def increase_indent(self, flow: bool = False, indentless: bool = False) -> None:
        return super().increase_indent(flow, False)


def _str(dumper: yaml.SafeDumper, value: str) -> yaml.ScalarNode:
    style = "|" if "\n" in value else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_Dumper.add_representer(str, _str)


def rules_resource() -> dict[str, Any]:
    local = yaml.safe_load((LOCAL / "slo-rules.yml").read_text())
    prometheus = yaml.safe_load((LOCAL / "prometheus.yml").read_text())
    default_interval = prometheus["global"]["evaluation_interval"]
    groups = []
    for group in local["groups"]:
        rules = []
        for rule in group["rules"]:
            rule = dict(rule)
            advice = WHAT_TO_DO_ON_GKE.get(rule.get("alert", ""))
            if advice:
                rule["annotations"] = {**rule["annotations"], "what_to_do": advice}
            rules.append(rule)
        groups.append(
            {
                "name": group["name"],
                "interval": group.get("interval", default_interval),
                "rules": rules,
            }
        )
    return {
        "apiVersion": "monitoring.googleapis.com/v1",
        "kind": "Rules",
        "metadata": {"name": "switchyard-slos"},
        "spec": {"groups": groups},
    }


def dump(data: dict[str, Any]) -> str:
    # Wide enough that no line is folded: a folded expression is harder to compare by eye.
    return yaml.dump(data, Dumper=_Dumper, sort_keys=False, width=1000)


def write_promtool_files(resource: dict[str, Any], folder: Path) -> None:
    """The resource's groups as a rule file, and the local tests, expecting the GKE advice."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "slo-rules.yml").write_text(dump({"groups": resource["spec"]["groups"]}))
    tests = yaml.safe_load((LOCAL / "slo-rules.test.yml").read_text())
    for test in tests["tests"]:
        for check in test.get("alert_rule_test", []):
            advice = WHAT_TO_DO_ON_GKE.get(check["alertname"])
            for alert in check.get("exp_alerts") or []:
                if advice and "what_to_do" in alert.get("exp_annotations", {}):
                    alert["exp_annotations"]["what_to_do"] = advice
    (folder / "slo-rules.test.yml").write_text(dump(tests))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--promtool", type=Path, metavar="DIR", help="also write files to test")
    args = parser.parse_args()
    resource = rules_resource()
    OUT.write_text(HEADER + dump(resource))
    print(f"Wrote {OUT.relative_to(HERE.parents[2])}")
    if args.promtool:
        write_promtool_files(resource, args.promtool)
        print(f"Wrote slo-rules.yml and slo-rules.test.yml into {args.promtool}")


if __name__ == "__main__":
    main()

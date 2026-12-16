"""Unit tests for the plan action (run with: python3 -m unittest discover -s actions/plan/tests)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import plan  # noqa: E402

SHA = "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0"
BASE_SHA = "f0e1d2c3b4a5968778695a4b3c2d1e0f9a8b7c6d"


def monorepo() -> dict:
    """A Compose document shaped like the thesis deploy file (compose under deploy/)."""
    return {
        "x-ci": {"checks": ["apps/scraper/shared"]},
        "services": {
            "server": {
                "image": "ghcr.io/owner/thesis-server:${TAG:-main}",
                "build": {"context": "../apps/server"},
            },
            "processor": {
                "image": "ghcr.io/owner/thesis-processor:${TAG:-main}",
                "build": {"context": "..", "dockerfile": "apps/processor/Dockerfile"},
                "x-ci": {"watch": ["packages/**"]},
            },
            "kafka": {"image": "apache/kafka:3.8.0"},
        },
    }


class ResolveModeTest(unittest.TestCase):
    """Event and ref to pipeline mode."""

    def test_pull_request_is_check(self) -> None:
        self.assertEqual(plan.resolve_mode("pull_request", "refs/pull/7/merge"), "check")

    def test_main_push_is_publish(self) -> None:
        self.assertEqual(plan.resolve_mode("push", "refs/heads/main"), "publish")

    def test_manual_run_on_main_is_publish(self) -> None:
        self.assertEqual(plan.resolve_mode("workflow_dispatch", "refs/heads/main"), "publish")

    def test_other_branch_push_is_rejected(self) -> None:
        with self.assertRaisesRegex(plan.PlanError, "only from refs/heads/main"):
            plan.resolve_mode("push", "refs/heads/dev")

    def test_manual_run_on_other_branch_is_rejected(self) -> None:
        with self.assertRaises(plan.PlanError):
            plan.resolve_mode("workflow_dispatch", "refs/heads/dev")

    def test_version_tag_is_release(self) -> None:
        self.assertEqual(plan.resolve_mode("push", "refs/tags/v0.3.0"), "release")

    def test_other_tag_is_rejected(self) -> None:
        with self.assertRaises(plan.PlanError):
            plan.resolve_mode("push", "refs/tags/nightly")

    def test_unknown_event_is_rejected(self) -> None:
        with self.assertRaises(plan.PlanError):
            plan.resolve_mode("schedule", "refs/heads/dev")


class ImageRepositoryTest(unittest.TestCase):
    """Tag and digest stripping."""

    def test_strips_interpolated_tag(self) -> None:
        self.assertEqual(plan.image_repository("ghcr.io/o/app:${TAG:-main}", "s"), "ghcr.io/o/app")

    def test_strips_digest(self) -> None:
        self.assertEqual(plan.image_repository("ghcr.io/o/app@sha256:abc", "s"), "ghcr.io/o/app")

    def test_keeps_registry_port(self) -> None:
        self.assertEqual(plan.image_repository("localhost:5000/app:1", "s"), "localhost:5000/app")

    def test_untagged_image(self) -> None:
        self.assertEqual(plan.image_repository("ghcr.io/o/app", "s"), "ghcr.io/o/app")

    def test_rejects_uppercase(self) -> None:
        with self.assertRaises(plan.PlanError):
            plan.image_repository("ghcr.io/Owner/app:1", "s")


class ParseComposeTest(unittest.TestCase):
    """Compose contract parsing."""

    def test_monorepo_paths_are_repo_relative(self) -> None:
        services, checks = plan.parse_compose(monorepo(), "deploy/compose.yaml")
        by_name = {svc.name: svc for svc in services}
        self.assertEqual(list(by_name), ["server", "processor"])  # kafka has no build section
        self.assertEqual(by_name["server"].context, "apps/server")
        self.assertEqual(by_name["server"].dockerfile, "apps/server/Dockerfile")
        self.assertEqual(by_name["server"].dir, "apps/server")
        self.assertEqual(by_name["processor"].context, ".")
        self.assertEqual(by_name["processor"].dir, "apps/processor")
        self.assertEqual(by_name["processor"].watch, ("apps/processor/**", "packages/**"))
        self.assertEqual([chk.dir for chk in checks], ["apps/scraper/shared"])

    def test_single_service_at_root(self) -> None:
        compose = {"services": {"api": {"image": "ghcr.io/o/api:${TAG:-main}", "build": "."}}}
        (svc,), checks = plan.parse_compose(compose, "compose.yaml")
        self.assertEqual((svc.context, svc.dockerfile, svc.dir, svc.watch), (".", "Dockerfile", ".", ("**",)))
        self.assertEqual(checks, [])

    def test_x_ci_path_overrides_makefile_dir(self) -> None:
        compose = {"services": {"api": {"image": "ghcr.io/o/api", "build": ".", "x-ci": {"path": "services/api"}}}}
        (svc,), _ = plan.parse_compose(compose, "compose.yaml")
        self.assertEqual(svc.dir, "services/api")

    def test_x_ci_platforms_override(self) -> None:
        compose = {
            "services": {
                "scraper": {
                    "image": "ghcr.io/o/scraper",
                    "build": ".",
                    "x-ci": {"platforms": "linux/amd64"},
                },
                "api": {"image": "ghcr.io/o/api", "build": "."},
            }
        }
        services, _ = plan.parse_compose(compose, "compose.yaml")
        by_name = {svc.name: svc for svc in services}
        self.assertEqual(by_name["scraper"].platforms, "linux/amd64")
        self.assertEqual(by_name["api"].platforms, "")
        built = plan.build_plan(compose, "compose.yaml", "publish", SHA, None)["build"]
        entries = {item["name"]: item for item in built}
        self.assertEqual(entries["scraper"]["platforms"], "linux/amd64")
        self.assertEqual(entries["api"]["platforms"], "")

    def test_x_ci_platforms_must_be_non_empty_string(self) -> None:
        for bad in ("", "   ", ["linux/amd64"], 123):
            compose = {"services": {"api": {"image": "ghcr.io/o/api", "build": ".", "x-ci": {"platforms": bad}}}}
            with self.assertRaises(plan.PlanError):
                plan.parse_compose(compose, "compose.yaml")

    def test_target_and_args(self) -> None:
        compose = {
            "services": {
                "api": {
                    "image": "ghcr.io/o/api",
                    "build": {"context": ".", "target": "runtime", "args": {"A": "1", "FROM_ENV": None}},
                },
                "web": {"image": "ghcr.io/o/web", "build": {"context": "web", "args": ["B=2", "ONLY_NAME"]}},
            }
        }
        api, web = plan.parse_compose(compose, "compose.yaml")[0]
        self.assertEqual((api.target, api.args), ("runtime", ("A=1",)))
        self.assertEqual(web.args, ("B=2",))

    def test_missing_image_is_rejected(self) -> None:
        with self.assertRaisesRegex(plan.PlanError, "needs an image"):
            plan.parse_compose({"services": {"api": {"build": "."}}}, "compose.yaml")

    def test_shared_image_with_different_builds_is_rejected(self) -> None:
        compose = {
            "services": {
                "a": {"image": "ghcr.io/o/x:1", "build": "a"},
                "b": {"image": "ghcr.io/o/x:2", "build": "b"},
            }
        }
        with self.assertRaisesRegex(plan.PlanError, "build it differently"):
            plan.parse_compose(compose, "compose.yaml")

    def test_shared_image_with_identical_build_is_built_once(self) -> None:
        compose = {
            "services": {
                "server-bootstrap": {"image": "ghcr.io/o/server:${TAG:-main}", "build": {"context": "../apps/server"}},
                "server": {"image": "ghcr.io/o/server:${TAG:-main}", "build": {"context": "../apps/server"}},
            }
        }
        services, _ = plan.parse_compose(compose, "deploy/compose.yaml")
        self.assertEqual([(svc.name, svc.image) for svc in services], [("server-bootstrap", "ghcr.io/o/server")])

    def test_inline_dockerfile_is_rejected(self) -> None:
        compose = {"services": {"a": {"image": "ghcr.io/o/a", "build": {"dockerfile_inline": "FROM scratch"}}}}
        with self.assertRaisesRegex(plan.PlanError, "dockerfile_inline"):
            plan.parse_compose(compose, "compose.yaml")

    def test_context_outside_repo_is_rejected(self) -> None:
        compose = {"services": {"a": {"image": "ghcr.io/o/a", "build": "../other"}}}
        with self.assertRaisesRegex(plan.PlanError, "escapes the repository"):
            plan.parse_compose(compose, "compose.yaml")

    def test_no_buildable_service_is_rejected(self) -> None:
        with self.assertRaisesRegex(plan.PlanError, "nothing to build"):
            plan.parse_compose({"services": {"db": {"image": "postgres:17"}}}, "compose.yaml")

    def test_watch_must_be_a_string_list(self) -> None:
        compose = {"services": {"a": {"image": "ghcr.io/o/a", "build": ".", "x-ci": {"watch": "packages/**"}}}}
        with self.assertRaisesRegex(plan.PlanError, "list of strings"):
            plan.parse_compose(compose, "compose.yaml")


class BuildPlanTest(unittest.TestCase):
    """Matrix selection per mode and change set."""

    def names(self, result: dict, key: str) -> list[str]:
        return [item["name"] for item in result[key]]

    def test_check_everything_when_changes_unknown(self) -> None:
        result = plan.build_plan(monorepo(), "deploy/compose.yaml", "check", SHA, None)
        self.assertEqual(self.names(result, "build"), ["server", "processor"])
        self.assertEqual(self.names(result, "checks"), ["server", "processor", "apps/scraper/shared"])
        self.assertEqual(result["sha-tag"], "sha-a1b2c3d")

    def test_check_only_changed_service(self) -> None:
        result = plan.build_plan(monorepo(), "deploy/compose.yaml", "check", SHA, ["apps/server/main.go"])
        self.assertEqual(self.names(result, "build"), ["server"])
        self.assertEqual(self.names(result, "checks"), ["server"])

    def test_extra_watch_triggers_check(self) -> None:
        result = plan.build_plan(monorepo(), "deploy/compose.yaml", "check", SHA, ["packages/contracts/x.py"])
        self.assertEqual(self.names(result, "build"), ["processor"])

    def test_publish_without_changes_builds_every_image_and_skips_checks(self) -> None:
        result = plan.build_plan(monorepo(), "deploy/compose.yaml", "publish", SHA, None)
        self.assertEqual(self.names(result, "build"), ["server", "processor"])
        self.assertEqual([item["carry-from"] for item in result["build"]], ["", ""])
        self.assertEqual(result["checks"], [])

    def test_publish_builds_changed_and_carries_the_rest(self) -> None:
        result = plan.build_plan(monorepo(), "deploy/compose.yaml", "publish", SHA, ["apps/server/main.go"],
                                 base_sha=BASE_SHA)
        carry = {item["name"]: item["carry-from"] for item in result["build"]}
        self.assertEqual(carry, {"server": "", "processor": "sha-f0e1d2c"})
        self.assertEqual(result["checks"], [])

    def test_publish_unrelated_change_carries_everything(self) -> None:
        result = plan.build_plan(monorepo(), "deploy/compose.yaml", "publish", SHA, ["docs/readme.md"],
                                 base_sha=BASE_SHA)
        self.assertEqual([item["carry-from"] for item in result["build"]], ["sha-f0e1d2c"] * 2)
        self.assertEqual(self.names(result, "all"), ["server", "processor"])

    def test_publish_workflow_change_builds_everything(self) -> None:
        result = plan.build_plan(monorepo(), "deploy/compose.yaml", "publish", SHA, [".github/workflows/x.yml"],
                                 base_sha=BASE_SHA)
        self.assertEqual([item["carry-from"] for item in result["build"]], ["", ""])

    def test_publish_runtime_compose_edit_carries_everything(self) -> None:
        head = monorepo()
        head["services"]["server"]["restart"] = "no"
        result = plan.build_plan(head, "deploy/compose.yaml", "publish", SHA, ["deploy/compose.yaml"],
                                 base=(monorepo(), None), base_sha=BASE_SHA)
        self.assertEqual([item["carry-from"] for item in result["build"]], ["sha-f0e1d2c"] * 2)

    def test_publish_change_list_needs_base_sha(self) -> None:
        with self.assertRaisesRegex(plan.PlanError, "base commit"):
            plan.build_plan(monorepo(), "deploy/compose.yaml", "publish", SHA, ["apps/server/main.go"])

    def test_promotion_checks_and_builds_nothing(self) -> None:
        result = plan.build_plan(monorepo(), "deploy/compose.yaml", "check", SHA, ["apps/server/main.go"],
                                 promotion=True)
        self.assertEqual((result["checks"], result["build"]), ([], []))
        self.assertEqual(self.names(result, "all"), ["server", "processor"])

    def test_promotion_flag_does_not_affect_publish(self) -> None:
        result = plan.build_plan(monorepo(), "deploy/compose.yaml", "publish", SHA, None, promotion=True)
        self.assertEqual(self.names(result, "build"), ["server", "processor"])

    def test_check_dir_change_runs_only_its_checks(self) -> None:
        result = plan.build_plan(monorepo(), "deploy/compose.yaml", "check", SHA, ["apps/scraper/shared/a.py"])
        self.assertEqual(self.names(result, "checks"), ["apps/scraper/shared"])
        self.assertEqual(result["build"], [])

    def test_compose_change_without_base_checks_everything(self) -> None:
        result = plan.build_plan(monorepo(), "deploy/compose.yaml", "check", SHA, ["deploy/compose.yaml"])
        self.assertEqual(self.names(result, "build"), ["server", "processor"])

    def test_workflow_change_checks_everything(self) -> None:
        result = plan.build_plan(monorepo(), "deploy/compose.yaml", "check", SHA, [".github/workflows/ci.yml"])
        self.assertEqual(self.names(result, "build"), ["server", "processor"])

    def test_unrelated_change_checks_nothing(self) -> None:
        result = plan.build_plan(monorepo(), "deploy/compose.yaml", "check", SHA, ["docs/readme.md"])
        self.assertEqual((result["build"], result["checks"]), ([], []))

    def test_release_only_lists_all_images(self) -> None:
        result = plan.build_plan(monorepo(), "deploy/compose.yaml", "release", SHA, None)
        self.assertEqual((result["checks"], result["build"]), ([], []))
        self.assertEqual(self.names(result, "all"), ["server", "processor"])

    def test_build_entry_carries_docker_inputs(self) -> None:
        result = plan.build_plan(monorepo(), "deploy/compose.yaml", "check", SHA, None)
        processor = result["build"][1]
        self.assertEqual(processor["context"], ".")
        self.assertEqual(processor["dockerfile"], "apps/processor/Dockerfile")
        self.assertEqual((processor["target"], processor["args"], processor["carry-from"]), ("", "", ""))

    def test_short_sha_is_rejected(self) -> None:
        with self.assertRaises(plan.PlanError):
            plan.build_plan(monorepo(), "deploy/compose.yaml", "check", "abc", None)


class ComposeDiffTest(unittest.TestCase):
    """A Compose edit selects only the services whose build definition changed."""

    def check(self, head: dict, base: dict, changed: list[str] | None = None) -> dict:
        return plan.build_plan(head, "deploy/compose.yaml", "check", SHA,
                               changed or ["deploy/compose.yaml"], base=(base, None))

    def names(self, result: dict, key: str) -> list[str]:
        return [item["name"] for item in result[key]]

    def test_runtime_only_edit_builds_nothing(self) -> None:
        head = monorepo()
        head["services"]["server"].update(restart="no", environment={"A": "1"}, ports=["8080:8080"],
                                          healthcheck={"test": ["CMD", "true"]}, networks=["edge"])
        head["services"]["kafka"]["restart"] = "always"
        result = self.check(head, monorepo())
        self.assertEqual((result["build"], result["checks"]), ([], []))

    def test_build_arg_change_builds_that_service(self) -> None:
        head = monorepo()
        head["services"]["processor"]["build"]["args"] = {"MODEL": "large"}
        self.assertEqual(self.names(self.check(head, monorepo()), "build"), ["processor"])

    def test_dockerfile_and_target_changes_count(self) -> None:
        head = monorepo()
        head["services"]["server"]["build"] = {"context": "../apps/server", "target": "prod"}
        head["services"]["processor"]["build"]["dockerfile"] = "apps/processor/Dockerfile.gpu"
        self.assertEqual(self.names(self.check(head, monorepo()), "build"), ["server", "processor"])

    def test_image_rename_builds_that_service(self) -> None:
        head = monorepo()
        head["services"]["server"]["image"] = "ghcr.io/owner/thesis-api:${TAG:-main}"
        self.assertEqual(self.names(self.check(head, monorepo()), "build"), ["server"])

    def test_image_tag_change_builds_nothing(self) -> None:
        head = monorepo()
        head["services"]["server"]["image"] = "ghcr.io/owner/thesis-server:${TAG:-latest}"
        self.assertEqual(self.check(head, monorepo())["build"], [])

    def test_watch_change_builds_that_service(self) -> None:
        head = monorepo()
        head["services"]["processor"]["x-ci"]["watch"] = ["packages/**", "proto/**"]
        result = self.check(head, monorepo())
        self.assertEqual(self.names(result, "build"), ["processor"])
        self.assertEqual(self.names(result, "checks"), ["processor"])

    def test_new_service_builds_only_it(self) -> None:
        head = monorepo()
        head["services"]["scraper"] = {"image": "ghcr.io/owner/thesis-scraper:${TAG:-main}",
                                       "build": {"context": "../apps/scraper"}}
        self.assertEqual(self.names(self.check(head, monorepo()), "build"), ["scraper"])

    def test_new_check_dir_runs_only_its_checks(self) -> None:
        head = monorepo()
        head["x-ci"]["checks"].append("packages/contracts")
        result = self.check(head, monorepo())
        self.assertEqual(self.names(result, "checks"), ["packages/contracts"])
        self.assertEqual(result["build"], [])

    def test_compose_edit_plus_code_change_unions(self) -> None:
        head = monorepo()
        head["services"]["server"]["restart"] = "no"
        result = self.check(head, monorepo(), ["deploy/compose.yaml", "packages/x.py"])
        self.assertEqual(self.names(result, "build"), ["processor"])

    def test_incomparable_base_selects_everything(self) -> None:
        base = {"services": {"kafka": {"image": "apache/kafka:3.8.0"}}}
        self.assertEqual(self.names(self.check(monorepo(), base), "build"), ["server", "processor"])

    def test_overlay_runtime_and_build_edits(self) -> None:
        head_overlay = build_overlay()
        head_overlay["services"]["worker"]["build"]["args"] = {"V": "2"}
        head_deploy = deploy_file()
        head_deploy["services"]["api"]["restart"] = "no"
        result = plan.build_plan(head_deploy, "compose.yaml", "check", SHA,
                                 ["compose.yaml", "compose.override.yaml"],
                                 build_overlay=head_overlay, build_compose_file="compose.override.yaml",
                                 owned_registry="ghcr.io/owner/", base=(deploy_file(), build_overlay()))
        self.assertEqual(self.names(result, "build"), ["worker"])

    def test_overlay_added_since_base_selects_everything(self) -> None:
        result = plan.build_plan(deploy_file(), "compose.yaml", "check", SHA, ["compose.override.yaml"],
                                 build_overlay=build_overlay(), build_compose_file="compose.override.yaml",
                                 owned_registry="ghcr.io/owner/", base=(deploy_file(), None))
        self.assertEqual({item["name"] for item in result["build"]}, {"api", "worker"})


def deploy_file() -> dict:
    """A deploy Compose file without build sections (what the platform runs)."""
    return {
        "services": {
            "api": {"image": "ghcr.io/owner/app-api:${TAG:-main}", "restart": "unless-stopped"},
            "worker": {"image": "ghcr.io/owner/app-worker:${TAG:-main}", "environment": {"X": "1"}},
            "db": {"image": "postgres:17"},
        },
    }


def build_overlay() -> dict:
    """The matching build overlay (compose.override.yaml)."""
    return {
        "x-ci": {"checks": ["libs/shared"]},
        "services": {
            "api": {
                "build": {"context": ".", "dockerfile": "services/api/Dockerfile"},
                "x-ci": {"watch": ["libs/shared/**"]},
            },
            "worker": {"build": {"context": "services/worker"}},
        },
    }


class BuildOverlayTest(unittest.TestCase):
    """A deploy file plus a build overlay behaves like one combined file."""

    def plan_with_overlay(self, overlay: dict, changed: list[str] | None = None, mode: str = "check") -> dict:
        return plan.build_plan(
            deploy_file(),
            "compose.yaml",
            mode,
            SHA,
            changed,
            build_overlay=overlay,
            build_compose_file="compose.override.yaml",
            owned_registry="ghcr.io/owner/",
        )

    def test_overlay_supplies_build_and_x_ci(self) -> None:
        result = self.plan_with_overlay(build_overlay())
        builds = {item["name"]: item for item in result["build"]}
        self.assertEqual(builds["api"]["dockerfile"], "services/api/Dockerfile")
        self.assertEqual(builds["worker"]["dockerfile"], "services/worker/Dockerfile")
        self.assertIn("libs/shared", [item["name"] for item in result["checks"]])

    def test_overlay_watch_applies(self) -> None:
        result = self.plan_with_overlay(build_overlay(), changed=["libs/shared/greeting.go"])
        self.assertEqual([item["name"] for item in result["build"]], ["api"])

    def test_overlay_change_checks_everything(self) -> None:
        result = self.plan_with_overlay(build_overlay(), changed=["compose.override.yaml"])
        self.assertEqual({item["name"] for item in result["build"]}, {"api", "worker"})

    def test_owned_image_without_build_is_rejected(self) -> None:
        overlay = build_overlay()
        del overlay["services"]["worker"]
        with self.assertRaisesRegex(plan.PlanError, "worker"):
            self.plan_with_overlay(overlay)

    def test_external_service_is_exempt(self) -> None:
        overlay = build_overlay()
        overlay["services"]["worker"] = {"x-ci": {"external": True}}
        result = self.plan_with_overlay(overlay)
        self.assertEqual([item["name"] for item in result["all"]], ["api"])

    def test_owned_registry_match_ignores_case(self) -> None:
        overlay = build_overlay()
        del overlay["services"]["worker"]
        with self.assertRaises(plan.PlanError):
            plan.build_plan(deploy_file(), "compose.yaml", "publish", SHA, None,
                            build_overlay=overlay, build_compose_file="compose.override.yaml",
                            owned_registry="GHCR.IO/Owner/")

    def test_merge_keeps_base_keys_and_inputs_untouched(self) -> None:
        base, overlay = deploy_file(), build_overlay()
        merged = plan.merge_compose(base, overlay)
        self.assertEqual(merged["services"]["api"]["restart"], "unless-stopped")
        self.assertIn("build", merged["services"]["api"])
        self.assertNotIn("build", base["services"]["api"])

    def test_overlay_scalars_and_lists_replace_base(self) -> None:
        merged = plan.merge_compose({"a": {"b": [1, 2], "c": "x"}}, {"a": {"b": [3], "c": "y"}})
        self.assertEqual(merged, {"a": {"b": [3], "c": "y"}})


class MainTest(unittest.TestCase):
    """CLI behaviour, including the $GITHUB_OUTPUT format."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.compose_json = self.dir / "compose.json"
        self.compose_json.write_text(json.dumps(monorepo()), encoding="utf-8")
        self.output = self.dir / "github_output"
        self.output.write_text("", encoding="utf-8")
        self.addCleanup(self.tmp.cleanup)

    def run_main(self, *extra: str) -> int:
        argv = [
            "--compose-json", str(self.compose_json),
            "--compose-file", "deploy/compose.yaml",
            "--event", "push",
            "--ref", "refs/heads/main",
            "--sha", SHA,
            *extra,
        ]
        previous = os.environ.get("GITHUB_OUTPUT")
        os.environ["GITHUB_OUTPUT"] = str(self.output)
        try:
            return plan.main(argv)
        finally:
            if previous is None:
                del os.environ["GITHUB_OUTPUT"]
            else:
                os.environ["GITHUB_OUTPUT"] = previous

    def outputs(self) -> dict[str, str]:
        lines = self.output.read_text(encoding="utf-8").splitlines()
        return dict(line.split("=", 1) for line in lines)

    def test_writes_single_line_json_outputs(self) -> None:
        changed = self.dir / "changed.txt"
        changed.write_text("apps/server/main.go\n\n", encoding="utf-8")
        self.assertEqual(self.run_main("--changed-files", str(changed), "--base-sha", BASE_SHA), 0)
        out = self.outputs()
        self.assertEqual(out["mode"], "publish")
        self.assertEqual(out["sha-tag"], "sha-a1b2c3d")
        build = {item["name"]: item["carry-from"] for item in json.loads(out["build"])}
        self.assertEqual(build, {"server": "", "processor": "sha-f0e1d2c"})

    def test_base_compose_flags(self) -> None:
        head = monorepo()
        head["services"]["server"]["restart"] = "no"
        self.compose_json.write_text(json.dumps(head), encoding="utf-8")
        base_json = self.dir / "base.json"
        base_json.write_text(json.dumps(monorepo()), encoding="utf-8")
        changed = self.dir / "changed.txt"
        changed.write_text("deploy/compose.yaml\n", encoding="utf-8")
        code = self.run_main("--event", "pull_request", "--ref", "refs/pull/7/merge",
                             "--changed-files", str(changed), "--base-compose-json", str(base_json))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(self.outputs()["build"]), [])

    def test_promotion_flag(self) -> None:
        code = self.run_main("--event", "pull_request", "--ref", "refs/pull/7/merge", "--promotion")
        self.assertEqual(code, 0)
        self.assertEqual((self.outputs()["checks"], self.outputs()["build"]), ("[]", "[]"))

    def test_base_overlay_needs_base_compose(self) -> None:
        with self.assertRaises(SystemExit):
            self.run_main("--base-build-compose-json", "x.json")

    def test_base_compose_must_be_a_mapping(self) -> None:
        base_json = self.dir / "base.json"
        base_json.write_text("[]", encoding="utf-8")
        self.assertEqual(self.run_main("--base-compose-json", str(base_json)), 1)

    def test_build_overlay_flags(self) -> None:
        self.compose_json.write_text(json.dumps(deploy_file()), encoding="utf-8")
        overlay_json = self.dir / "compose-build.json"
        overlay_json.write_text(json.dumps(build_overlay()), encoding="utf-8")
        argv = [
            "--compose-json", str(self.compose_json),
            "--compose-file", "compose.yaml",
            "--event", "push",
            "--ref", "refs/heads/main",
            "--sha", SHA,
            "--build-compose-json", str(overlay_json),
            "--build-compose-file", "compose.override.yaml",
            "--owned-registry", "ghcr.io/owner/",
        ]
        os.environ["GITHUB_OUTPUT"] = str(self.output)
        self.addCleanup(os.environ.pop, "GITHUB_OUTPUT", None)
        self.assertEqual(plan.main(argv), 0)
        self.assertEqual({item["name"] for item in json.loads(self.outputs()["build"])}, {"api", "worker"})

    def test_overlay_flags_must_come_together(self) -> None:
        with self.assertRaises(SystemExit):
            self.run_main("--build-compose-file", "compose.override.yaml")

    def test_contract_error_returns_one(self) -> None:
        self.compose_json.write_text(json.dumps({"services": {}}), encoding="utf-8")
        self.assertEqual(self.run_main(), 1)
        self.assertEqual(self.output.read_text(encoding="utf-8"), "")


if __name__ == "__main__":
    unittest.main()

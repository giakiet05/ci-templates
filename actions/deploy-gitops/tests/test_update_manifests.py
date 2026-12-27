"""Unit tests for the deploy-gitops manifest updater (run with: python3 -m unittest discover -s actions/deploy-gitops/tests)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import update_manifests  # noqa: E402


class ParseImagesJsonTest(unittest.TestCase):
    """Parsing the images JSON payload from actions/plan."""

    def test_parses_plan_all_objects(self) -> None:
        raw = json.dumps(
            [
                {"name": "server", "image": "ghcr.io/giakiet05/trendgi-server"},
                {"name": "web", "image": "ghcr.io/giakiet05/trendgi-user-web"},
            ]
        )
        self.assertEqual(
            update_manifests.parse_images_json(raw),
            {"ghcr.io/giakiet05/trendgi-server", "ghcr.io/giakiet05/trendgi-user-web"},
        )

    def test_parses_plain_string_list_and_strips_tags(self) -> None:
        raw = json.dumps(["ghcr.io/giakiet05/simo-server:latest", "localhost:5000/app:1"])
        self.assertEqual(
            update_manifests.parse_images_json(raw),
            {"ghcr.io/giakiet05/simo-server", "localhost:5000/app"},
        )

    def test_rejects_invalid_or_empty_json(self) -> None:
        with self.assertRaises(update_manifests.UpdateError):
            update_manifests.parse_images_json("not-json")
        with self.assertRaises(update_manifests.UpdateError):
            update_manifests.parse_images_json("[]")
        with self.assertRaises(update_manifests.UpdateError):
            update_manifests.parse_images_json('[{"name": "missing-image"}]')


class StripTagAndDigestTest(unittest.TestCase):
    """Repository extraction from container image references."""

    def test_handles_tags_digests_and_ports(self) -> None:
        self.assertEqual(
            update_manifests.strip_tag_and_digest("ghcr.io/o/app:main"),
            "ghcr.io/o/app",
        )
        self.assertEqual(
            update_manifests.strip_tag_and_digest("ghcr.io/o/app@sha256:abcdef"),
            "ghcr.io/o/app",
        )
        self.assertEqual(
            update_manifests.strip_tag_and_digest("ghcr.io/o/app:v1.0.0@sha256:abcdef"),
            "ghcr.io/o/app",
        )
        self.assertEqual(
            update_manifests.strip_tag_and_digest("localhost:5000/o/app:latest"),
            "localhost:5000/o/app",
        )
        self.assertEqual(
            update_manifests.strip_tag_and_digest("localhost:5000/o/app"),
            "localhost:5000/o/app",
        )


class UpdateAppVersionTest(unittest.TestCase):
    """Replacement of the version the apps display."""

    def test_updates_the_value_and_keeps_references_quotes_and_comments(self) -> None:
        manifest = (
            "data:\n"
            '  APP_VERSION: "main" # shown in the footer\n'
            "  # APP_VERSION: old\n"
            "  APP_VERSION_NOTE: main\n"
            "env:\n"
            "  - name: APP_VERSION\n"
            "    valueFrom:\n"
            "      configMapKeyRef:\n"
            "        key: APP_VERSION\n"
        )
        updated, replacements = update_manifests.update_app_version(manifest, "v1.2.0")
        self.assertEqual(replacements, 1)
        self.assertEqual(
            updated,
            manifest.replace('APP_VERSION: "main"', 'APP_VERSION: "v1.2.0"'),
        )

    def test_is_idempotent_and_keeps_crlf(self) -> None:
        updated, replacements = update_manifests.update_app_version("  APP_VERSION: main\r\n", "v1.2.0")
        self.assertEqual((updated, replacements), ("  APP_VERSION: v1.2.0\r\n", 1))
        self.assertEqual(update_manifests.update_app_version(updated, "v1.2.0"), (updated, 0))

    def test_update_manifests_changes_images_and_version_together(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app").mkdir()
            (root / "app" / "configmap.yaml").write_text('  APP_VERSION: "main"\n', encoding="utf-8")
            (root / "app" / "server.yaml").write_text("  image: ghcr.io/o/app:main\n", encoding="utf-8")
            result = update_manifests.update_manifests(root, "app", {"ghcr.io/o/app"}, "v1.2.0")
            self.assertEqual(result.files_changed, ["app/configmap.yaml", "app/server.yaml"])
            self.assertEqual((result.replacements, result.version_replacements), (1, 1))
            self.assertEqual(
                (root / "app" / "configmap.yaml").read_text(encoding="utf-8"), '  APP_VERSION: "v1.2.0"\n'
            )


class UpdateContentTest(unittest.TestCase):
    """Line-level YAML image tag replacement."""

    def test_updates_init_and_main_containers_preserving_comments_and_other_images(self) -> None:
        manifest = (
            "spec:\n"
            "  initContainers:\n"
            "    - name: wait\n"
            "      image: busybox:1.36\n"
            "    - name: bootstrap\n"
            "      image: ghcr.io/giakiet05/trendgi-server:main # keep comment\n"
            "  containers:\n"
            "    # image: ghcr.io/giakiet05/trendgi-server:old\n"
            "    - name: server\n"
            '      image: "ghcr.io/giakiet05/trendgi-server:main"\n'
            "    - image: 'ghcr.io/giakiet05/trendgi-server@sha256:1234'\n"
        )
        updated, matched, replacements, occurrences = update_manifests.update_content(
            manifest, {"ghcr.io/giakiet05/trendgi-server"}, "v1.2.0"
        )
        self.assertEqual(matched, {"ghcr.io/giakiet05/trendgi-server"})
        self.assertEqual(occurrences, 3)
        self.assertEqual(replacements, 3)
        self.assertIn("image: busybox:1.36", updated)
        self.assertIn("# image: ghcr.io/giakiet05/trendgi-server:old", updated)
        self.assertIn("image: ghcr.io/giakiet05/trendgi-server:v1.2.0 # keep comment", updated)
        self.assertIn('image: "ghcr.io/giakiet05/trendgi-server:v1.2.0"', updated)
        self.assertIn("- image: 'ghcr.io/giakiet05/trendgi-server:v1.2.0'", updated)

    def test_does_not_match_prefix_collision(self) -> None:
        manifest = "      image: ghcr.io/giakiet05/simo-server:latest\n"
        updated, matched, replacements, occurrences = update_manifests.update_content(
            manifest, {"ghcr.io/giakiet05/simo"}, "v1.0.0"
        )
        self.assertEqual(updated, manifest)
        self.assertEqual(matched, set())
        self.assertEqual(replacements, 0)
        self.assertEqual(occurrences, 0)

    def test_idempotent_when_already_at_target_version(self) -> None:
        manifest = "      image: ghcr.io/giakiet05/simo-server:v1.0.0\n"
        updated, matched, replacements, occurrences = update_manifests.update_content(
            manifest, {"ghcr.io/giakiet05/simo-server"}, "v1.0.0"
        )
        self.assertEqual(updated, manifest)
        self.assertEqual(matched, {"ghcr.io/giakiet05/simo-server"})
        self.assertEqual(occurrences, 1)
        self.assertEqual(replacements, 0)


class UpdateManifestsTest(unittest.TestCase):
    """Directory and file scanning behavior."""

    def test_updates_directory_and_reports_unmatched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_dir = root / "apps" / "simo"
            app_dir.mkdir(parents=True)
            (app_dir / "server.yaml").write_text(
                "      image: ghcr.io/giakiet05/simo-server:latest\n", encoding="utf-8"
            )
            (app_dir / "notes.txt").write_text(
                "      image: ghcr.io/giakiet05/simo-server:latest\n", encoding="utf-8"
            )

            result = update_manifests.update_manifests(
                root,
                "apps/simo",
                {"ghcr.io/giakiet05/simo-server", "ghcr.io/giakiet05/simo-web"},
                "v0.4.0",
            )
            self.assertEqual(result.files_changed, ["apps/simo/server.yaml"])
            self.assertEqual(result.matched_images, {"ghcr.io/giakiet05/simo-server"})
            self.assertEqual(result.unmatched_images, {"ghcr.io/giakiet05/simo-web"})
            self.assertEqual(result.replacements, 1)
            self.assertIn(
                "v0.4.0", (app_dir / "server.yaml").read_text(encoding="utf-8")
            )
            # Non-YAML files are untouched.
            self.assertIn("latest", (app_dir / "notes.txt").read_text(encoding="utf-8"))

    def test_updates_single_manifest_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tools_dir = root / "apps" / "tools"
            tools_dir.mkdir(parents=True)
            target = tools_dir / "home-station.yaml"
            target.write_text(
                "      image: ghcr.io/giakiet05/home-station-server:latest\n", encoding="utf-8"
            )

            result = update_manifests.update_manifests(
                root,
                "apps/tools/home-station.yaml",
                {"ghcr.io/giakiet05/home-station-server"},
                "v0.1.0",
            )
            self.assertEqual(result.files_changed, ["apps/tools/home-station.yaml"])
            self.assertIn("v0.1.0", target.read_text(encoding="utf-8"))

    def test_fails_when_zero_images_match(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_dir = root / "apps" / "tools"
            app_dir.mkdir(parents=True)
            (app_dir / "adminer.yaml").write_text("      image: adminer:latest\n", encoding="utf-8")

            with self.assertRaisesRegex(update_manifests.UpdateError, "no matching image references"):
                update_manifests.update_manifests(
                    root, "apps/tools", {"ghcr.io/giakiet05/missing-app"}, "v1.0.0"
                )

    def test_rejects_path_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            with self.assertRaisesRegex(update_manifests.UpdateError, "escapes repository root"):
                update_manifests.update_manifests(
                    root, "../outside", {"ghcr.io/giakiet05/app"}, "v1.0.0"
                )


if __name__ == "__main__":
    unittest.main()

import json
import os
import subprocess
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import release


class ReleaseTests(unittest.TestCase):
    def test_channel_policy(self):
        tags = {"v1.9.0": "a", "v1": "a", "v2.0.0": "b", "v3.0.0-rc1": "c"}
        self.assertEqual(release.channels("v1.10.0", True, tags), ["v1"])
        self.assertEqual(release.channels("v2.1.0", True, tags), ["v2", "latest"])
        self.assertEqual(release.channels("v3.0.0-rc2", True, tags), [])
        self.assertEqual(release.channels("v2.1.0", False, tags), [])
        with self.assertRaisesRegex(ValueError, "roll back"):
            release.channels("v1.8.0", True, tags)

    def test_registry_error_is_not_an_unused_tag(self):
        failure = subprocess.CompletedProcess([], 1, stderr="ERROR: access denied")
        with patch("release.subprocess.run", return_value=failure):
            with self.assertRaisesRegex(RuntimeError, "access denied"):
                release.inspect("ghcr.io/example/loop:v1.0.0")


class ReleaseFlowTests(unittest.TestCase):
    """Use real local Git refs; only GitHub and the image registry are simulated."""

    def setUp(self):
        stack = self.enterContext(ExitStack())
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        remote = str(root / "remote.git")
        stack.callback(os.chdir, Path.cwd())
        os.chdir(root)
        release.run("git", "init", "--bare", remote)
        release.run("git", "init", "-b", "main", "work")
        os.chdir("work")
        release.run("git", "config", "core.autocrlf", "false")
        release.run("git", "config", "user.name", "Test")
        release.run("git", "config", "user.email", "test@example.org")
        release.run("git", "remote", "add", "origin", remote)
        for loop in release.LOOPS:
            Path(loop).mkdir()
            Path(loop, "action.yaml").write_bytes(b"runs:\n  image: Dockerfile\n")
        release.run("git", "add", ".")
        release.run("git", "commit", "-m", "Source")
        release.run("git", "push", "origin", "HEAD", "HEAD:refs/tags/v1", "HEAD:refs/tags/v1.0.0")
        self.source = release.run("git", "rev-parse", "HEAD")
        self.version = "v1.1.0"
        stack.enter_context(patch.object(release, "REMOTE", remote))
        stack.enter_context(
            patch.dict(
                os.environ,
                {
                    "GITHUB_RUN_ID": "123",
                    "GITHUB_SHA": self.source,
                    "GITHUB_OUTPUT": str(root / "output"),
                    "SOURCE_REF": "main",
                    "VERSION": self.version,
                    "UPDATE_MAJOR": "true",
                    "INNER_DIGEST": "sha256:" + "1" * 64,
                    "OUTER_DIGEST": "sha256:" + "2" * 64,
                },
            )
        )
        self.registry = {}
        self.releases = {}
        self.calls = []
        git = release.run

        def command(*args, **kwargs):
            self.calls.append(args)
            if args[0] == "git":
                return git(*args, **kwargs)
            if args[:3] == ("gh", "api", "user"):
                return '{"id":123,"login":"admin"}'
            if args[:2] == ("gh", "api"):
                return "\n".join(self.releases.values())
            if args[:3] == ("gh", "release", "create"):
                self.assertEqual(release.peeled(release.refs(self.version), self.version), self.record.commit)
                self.assertIn("--verify-tag", args)
                self.releases[args[3]] = f"{args[3]}\tfalse\tfalse"
                return ""
            if args[:4] == ("docker", "buildx", "imagetools", "create"):
                self.registry[args[-2]] = self.registry[args[-1]]
                return ""
            self.fail(f"Unexpected command: {args}")

        stack.enter_context(patch.object(release, "run", command))
        stack.enter_context(patch.object(release, "inspect", self.registry.get))
        stack.enter_context(patch.object(release, "report"))
        release.plan()
        self.read_outputs()
        for loop, key in zip(release.LOOPS, ("INNER_DIGEST", "OUTER_DIGEST")):
            digest = os.environ[key]
            self.registry[f"{release.image(loop)}@{digest}"] = digest
            self.registry[f"{release.image(loop)}:{release.candidate(self.source)}"] = digest
        release.prepare()
        self.record = release.Release(**json.loads(Path("release.json").read_text()))

    def read_outputs(self):
        values = dict(
            line.split("=", 1) for line in Path(os.environ["GITHUB_OUTPUT"]).read_text().splitlines()
        )
        os.environ.update(SOURCE_SHA=values["source"], BUILD=values["build"])

    def test_prepare_never_tags_and_early_approval_cannot_promote(self):
        remote = release.refs(self.version)
        self.assertNotIn(self.version, remote)
        self.assertEqual(remote["v1"], self.source)
        self.assertEqual(remote[f"refs/heads/release/{self.version}"], self.record.commit)
        with self.assertRaisesRegex(ValueError, "Publication incomplete"):
            release.promote(self.record)
        self.assertFalse(any(call[0] == "docker" for call in self.calls))
        release.plan()
        self.read_outputs()
        self.assertEqual(os.environ["BUILD"], "false")
        release.prepare()
        with patch.dict(os.environ, GITHUB_RUN_ID="456"):
            with self.assertRaisesRegex(ValueError, "another run"):
                release.plan()

    def test_resume_after_tag_and_partial_image_promotion(self):
        release.push_tag(self.record, self.version)
        exact = release.refs(self.version)[self.version]
        release.publish(self.record)
        release.publish(self.record)
        remote = release.refs(self.version)
        self.assertEqual(remote[self.version], exact)
        self.assertEqual(release.peeled(remote, "v1"), self.record.commit)
        self.assertEqual(sum(call[:3] == ("gh", "release", "create") for call in self.calls), 1)
        self.registry[f"{release.image('inner-loop')}:{self.version}"] = self.record.digests["inner-loop"]
        release.promote(self.record)
        release.promote(self.record)
        self.assertEqual(sum(call[0] == "docker" for call in self.calls), 5)
        for loop in release.LOOPS:
            for tag in (self.version, "v1", "latest"):
                self.assertEqual(self.registry[f"{release.image(loop)}:{tag}"], self.record.digests[loop])

    def test_conflicting_exact_image_prevents_publication(self):
        self.registry[f"{release.image('outer-loop')}:{self.version}"] = "sha256:" + "3" * 64
        with self.assertRaisesRegex(ValueError, "Refusing to overwrite"):
            release.publish(self.record)
        self.assertNotIn(self.version, release.refs(self.version))

    def test_stale_major_lease_does_not_overwrite_another_push(self):
        release.push_tag(self.record, self.version)
        snapshot = release.refs(self.version)
        release.run("git", "push", "--force", "origin", f"{snapshot[self.version]}:refs/tags/v1")
        with patch.object(release, "refs", return_value=snapshot):
            with self.assertRaises(subprocess.CalledProcessError):
                release.push_tag(self.record, "v1")
        self.assertEqual(release.refs(self.version)["v1"], snapshot[self.version])

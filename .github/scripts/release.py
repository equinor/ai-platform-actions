"""Prepare a release, publish Git refs as a maintainer, then promote verified images."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from pin_action_image import pin

REPO = "equinor/ai-platform-actions"
REMOTE = f"https://github.com/{REPO}.git"
LOOPS = ("inner-loop", "outer-loop")
VERSION = re.compile(
    r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-[A-Za-z0-9]+(?:\.[A-Za-z0-9]+)*)?"
)
SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def run(*args: str, data: bytes | None = None) -> str:
    result = subprocess.run(args, input=data, stdout=subprocess.PIPE, check=True)
    return result.stdout.decode("utf-8").strip()


def report(message: str) -> None:
    print(message, flush=True)
    if "GITHUB_STEP_SUMMARY" in os.environ:
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            print(message, file=summary, end="\n\n")


def check_version(version: str) -> None:
    if not VERSION.fullmatch(version) or len(version) > 128:
        raise ValueError("Expected a release version such as v1.8.0 or v1.8.0-rc1")


def number(version: str) -> tuple[int, ...]:
    return tuple(map(int, version[1:].split("-")[0].split(".")))


def stable_tags(remote: dict[str, str]) -> list[str]:
    return [name for name in remote if VERSION.fullmatch(name) and "-" not in name]


def refs(version: str) -> dict[str, str]:
    output = run("git", "ls-remote", REMOTE, "refs/tags/v*", f"refs/heads/release/{version}")
    pairs = (line.split() for line in output.splitlines())
    return {name.removeprefix("refs/tags/"): oid for oid, name in pairs}


def peeled(remote: dict[str, str], tag: str) -> str | None:
    return remote.get(tag + "^{}", remote.get(tag))


def channels(version: str, update: bool, remote: dict[str, str]) -> list[str]:
    if not update or "-" in version:
        return []
    major = version.split(".")[0]
    current = number(version)
    stable = stable_tags(remote)
    same_major = [name for name in stable if name.startswith(major + ".")]
    if any(number(name) > current for name in same_major):
        raise ValueError(f"Refusing to roll back {major}; use update-major-tag=false for an older release")
    if major in remote and not any(peeled(remote, name) == peeled(remote, major) for name in same_major):
        raise ValueError(f"{major} does not match a known stable release; inspect it before promoting")
    return [major] if any(number(name) > current for name in stable) else [major, "latest"]


def published(version: str) -> bool:
    releases = run(
        "gh",
        "api",
        "--paginate",
        f"repos/{REPO}/releases?per_page=100",
        "--jq",
        ".[] | [.tag_name,.draft,.prerelease] | @tsv",
    )
    for line in releases.splitlines():
        tag, draft, prerelease = line.split("\t")
        if tag == version:
            if draft != "false" or (prerelease == "true") != ("-" in version):
                raise ValueError(f"Unexpected draft or prerelease status for {version}")
            return True
    return False


def image(loop: str) -> str:
    return f"ghcr.io/{REPO}/{loop}"


def inspect(reference: str) -> str | None:
    result = subprocess.run(
        ["docker", "buildx", "imagetools", "inspect", reference, "--format", "{{json .Manifest}}"],
        capture_output=True,
        text=True,
    )
    if result.returncode:
        if result.stderr.strip() == f"ERROR: {reference}: not found":
            return None
        raise RuntimeError(f"Cannot inspect {reference}: {result.stderr.strip()}")
    digest = json.loads(result.stdout)["digest"]
    if not DIGEST.fullmatch(digest):
        raise ValueError(f"Invalid manifest digest for {reference}")
    return digest


def candidate(source: str) -> str:
    return f"candidate-{source}-{os.environ['GITHUB_RUN_ID']}"


def plan() -> None:
    version = os.environ["VERSION"]
    check_version(version)
    requested = os.environ["SOURCE_REF"]
    main = os.environ["GITHUB_SHA"]
    if requested == "main":
        source = main
    else:
        if not SHA.fullmatch(requested):
            run("git", "check-ref-format", f"refs/heads/{requested}")
        ref = requested if SHA.fullmatch(requested) else f"refs/remotes/origin/{requested}"
        source = run("git", "rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
    run("git", "merge-base", "--is-ancestor", source, main)
    remote = refs(version)
    channels(version, os.environ["UPDATE_MAJOR"] == "true", remote)
    branch = remote.get(f"refs/heads/release/{version}")
    if not branch:
        if version in remote or published(version):
            raise ValueError(f"{version} already exists. Never rebuild an exact version.")
        for loop in LOOPS:
            if inspect(f"{image(loop)}:{version}") is not None:
                raise ValueError(f"{loop}:{version} already exists. Inspect the partial release.")
        run("git", "worktree", "add", "--detach", "source", source)
    elif run("git", "show", "-s", "--format=%s", branch) != commit_subject(version, source):
        raise ValueError(f"release/{version} belongs to another run. Resume that run, do not rebuild.")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print(f"source={source}\ncandidate={candidate(source)}\nbuild={str(not branch).lower()}", file=output)


def commit_subject(version: str, source: str) -> str:
    return f"Release {version}: pin {candidate(source)}"


@dataclass(frozen=True)
class Release:
    version: str
    source: str
    commit: str
    digests: dict[str, str]
    update_major: bool
    run_id: str

    def verify(self) -> list[str]:
        check_version(self.version)
        if not SHA.fullmatch(self.commit) or not SHA.fullmatch(self.source):
            raise ValueError("Expected full source and release commit IDs")
        if self.run_id != os.environ["GITHUB_RUN_ID"] or not isinstance(self.update_major, bool):
            raise ValueError("Invalid release run or promotion flag")
        remote = refs(self.version)
        if remote.get(f"refs/heads/release/{self.version}") != self.commit:
            raise ValueError("Release branch does not match the prepared commit")
        if self.version in remote and peeled(remote, self.version) != self.commit:
            raise ValueError(f"Refusing to replace immutable tag {self.version}")
        if run("git", "show", "-s", "--format=%P", self.commit) != self.source:
            raise ValueError("Release commit must have exactly the selected source as parent")
        paths = run("git", "diff", "--name-only", self.source, self.commit).splitlines()
        if paths != [f"{loop}/action.yaml" for loop in LOOPS]:
            raise ValueError("Unexpected files in release commit")
        for loop in LOOPS:
            digest = self.digests[loop]
            if not DIGEST.fullmatch(digest):
                raise ValueError(f"Invalid {loop} digest")
            path = f"{loop}/action.yaml"
            original = subprocess.check_output(["git", "show", f"{self.source}:{path}"]).decode()
            reference = f"{image(loop)}@{digest}"
            if (
                subprocess.check_output(["git", "show", f"{self.commit}:{path}"])
                != pin(original, reference).encode()
            ):
                raise ValueError(f"Unexpected change in {path}")
            if inspect(reference) != digest:
                raise ValueError(f"Missing or mismatched image: {reference}")
            if inspect(f"{image(loop)}:{self.version}") not in (None, digest):
                raise ValueError(f"Refusing to overwrite a different {loop}:{self.version} digest")
            report(f"{loop}: `{reference}`")
        aliases = channels(self.version, self.update_major, remote)
        report(
            f"{self.version}: source `{self.source}`, pinned commit `{self.commit}`, "
            f"aliases: {', '.join(aliases) or 'none (prerelease or opt-out)'}."
        )
        return aliases


def prepare() -> None:
    version, source = os.environ["VERSION"], os.environ["SOURCE_SHA"]
    check_version(version)
    digests = {}
    build = os.environ["BUILD"] == "true"
    for loop, key in zip(LOOPS, ("INNER_DIGEST", "OUTER_DIGEST")):
        digest = inspect(f"{image(loop)}:{candidate(source)}")
        if not digest or (build and digest != os.environ[key]):
            raise ValueError(f"{loop} candidate does not match build output")
        digests[loop] = digest
        if build:
            path = Path("source", loop, "action.yaml")
            path.write_bytes(pin(path.read_bytes().decode(), f"{image(loop)}@{digest}").encode())
    branch = f"refs/heads/release/{version}"
    if build:
        git = ("git", "-C", "source")
        run(
            *git,
            "-c",
            "user.name=github-actions[bot]",
            "-c",
            "user.email=41898282+github-actions[bot]@users.noreply.github.com",
            "commit",
            "-m",
            commit_subject(version, source),
            "--",
            "inner-loop/action.yaml",
            "outer-loop/action.yaml",
        )
        commit = run(*git, "rev-parse", "HEAD")
        run(
            "git", "push", "--no-follow-tags", f"--force-with-lease={branch}:", "origin", f"{commit}:{branch}"
        )
    else:
        commit = refs(version)[branch]
        if run("git", "show", "-s", "--format=%s", commit) != commit_subject(version, source):
            raise ValueError("Prepared branch changed during retry")
    release = Release(
        version, source, commit, digests, os.environ["UPDATE_MAJOR"] == "true", os.environ["GITHUB_RUN_ID"]
    )
    release.verify()
    Path("release.json").write_text(json.dumps(asdict(release)), encoding="utf-8")


def push_tag(release: Release, tag: str) -> None:
    remote = refs(release.version)
    if peeled(remote, tag) == release.commit:
        return
    ref = f"refs/tags/{tag}"
    options = []
    if tag == release.version:
        if tag in remote:
            raise ValueError(f"Refusing to replace immutable tag {tag}")
    else:
        if tag not in channels(release.version, release.update_major, remote):
            raise ValueError(f"{tag} is not eligible for promotion")
        options.append(f"--force-with-lease={ref}:{remote.get(tag, '')}")
    user = json.loads(run("gh", "api", "user"))
    login = user["login"]
    annotation = (
        f"object {release.commit}\ntype commit\ntag {tag}\n"
        f"tagger {login} <{user['id']}+{login}@users.noreply.github.com> {int(time.time())} +0000\n"
        f"\nRelease {release.version}\n"
    )
    # Build an annotated object without overwriting local tags shared by worktrees.
    oid = run("git", "mktag", data=annotation.encode())
    run(
        "git",
        "-c",
        "credential.https://github.com.helper=",
        "-c",
        "credential.https://github.com.helper=!gh auth git-credential",
        "push",
        "--no-follow-tags",
        "--recurse-submodules=no",
        *options,
        REMOTE,
        f"{oid}:{ref}",
    )
    if peeled(refs(release.version), tag) != release.commit:
        raise ValueError(f"Remote {tag} did not resolve to {release.commit}")
    report(f"Verified Git {tag} at {release.commit}")


def publish(release: Release) -> None:
    version = release.version
    check_version(version)
    run("git", "fetch", "--no-tags", "--no-write-fetch-head", REMOTE, f"refs/heads/release/{version}")
    aliases = release.verify()
    exists = published(version)
    remote = refs(version)
    if exists and version not in remote:
        raise ValueError("Published release is missing its exact Git tag")
    push_tag(release, version)
    if not exists:
        flags = ["--prerelease"] if "-" in version else []
        previous = [name for name in stable_tags(remote) if number(name) < number(version)]
        if previous:
            flags.extend(["--notes-start-tag", max(previous, key=number)])
        run(
            "gh",
            "release",
            "create",
            version,
            "--repo",
            REPO,
            "--verify-tag",
            "--title",
            version,
            "--target",
            f"release/{version}",
            "--generate-notes",
            f"--latest={str('latest' in aliases).lower()}",
            *flags,
        )
    if not published(version):
        raise ValueError(f"GitHub did not publish {version}; rerun the helper before approval")
    if aliases:
        push_tag(release, aliases[0])
    report(f"Verified https://github.com/{REPO}/releases/tag/{version}. Approve release-promotion now.")


def promote(release: Release) -> None:
    aliases = release.verify()
    version = release.version
    remote = refs(version)
    required = [version, *aliases[:1]]
    if not published(version) or any(peeled(remote, tag) != release.commit for tag in required):
        raise ValueError("Publication incomplete. Run the maintainer helper, then re-run the failed job.")
    for tag in required:
        report(f"Verified Git `{tag}` at `{release.commit}`")
    for tag in [version, *aliases]:
        if tag != version:
            current = refs(version)
            if (
                channels(version, release.update_major, current) != aliases
                or peeled(current, aliases[0]) != release.commit
            ):
                raise ValueError("Release superseded during promotion")
        for loop in LOOPS:
            target = f"{image(loop)}:{tag}"
            digest = release.digests[loop]
            actual = inspect(target)
            if actual != digest:
                if tag == version and actual is not None:
                    raise ValueError(f"Refusing to overwrite {target}")
                run(
                    "docker",
                    "buildx",
                    "imagetools",
                    "create",
                    "--prefer-index=false",
                    "--tag",
                    target,
                    f"{image(loop)}@{digest}",
                )
                if inspect(target) != digest:
                    raise ValueError(f"Digest verification failed for {target}")
            report(f"Verified `{target}` at `{digest}`")
    report(f"Released [{version}](https://github.com/{REPO}/releases/tag/{version})")


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["plan"]:
            plan()
        elif sys.argv[1:] == ["prepare"]:
            prepare()
        elif sys.argv[1:] == ["promote"]:
            promote(Release(**json.loads(Path("release.json").read_text(encoding="utf-8"))))
        elif len(sys.argv) == 3 and sys.argv[1] == "publish" and "GITHUB_ACTIONS" not in os.environ:
            publish(Release(**json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))))
        else:
            raise ValueError("Expected plan, prepare, promote or local publish <release.json>")
    except (ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        report(f"Release stopped: {error}")
        sys.exit(1)

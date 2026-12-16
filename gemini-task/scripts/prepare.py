"""Prepare a private, explicit snapshot for Gemini. No network or browser access."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile

BLOCKED = {
    ".git", ".ssh", ".aws", ".gnupg", ".storage", ".npmrc", ".netrc",
    ".pypirc", ".docker", ".kube", "id_rsa", "id_ed25519", "credentials.json",
    "cookies.txt", "cookies.json", "node_modules", "secrets", "__pycache__",
}


def relative(name):
    path = Path(name)
    if path.is_absolute() or not path.parts or ".." in path.parts or not name.isprintable():
        raise ValueError(f"需要明确的相对路径: {name!r}")
    for part in path.parts:
        key = part.casefold()
        if key in BLOCKED or key.startswith(".env") or key.endswith((".pem", ".key", ".p12", ".pfx")):
            raise ValueError(f"拒绝打包敏感或内部路径: {name}")
    return path


def select(root, path):
    current = root
    for part in path.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"拒绝符号链接: {current}")
    if not current.is_file() or not current.resolve(strict=True).is_relative_to(root):
        raise ValueError(f"需要根目录内的普通文件: {path}")
    return current


def inputs(args):
    root = args.root.resolve(strict=True)
    for name in args.file:
        path = relative(name)
        yield Path("project") / path, select(root, path)

    skills = {}
    for spec in args.skill:
        name, sep, location = spec.partition("=")
        if len(relative(name).parts) != 1 or Path(name).name != name or ":" in name:
            raise ValueError(f"无效 Skill 名: {name}")
        if name in skills:
            raise ValueError(f"重复 Skill: {name}")
        base = root if sep else (Path.home() / ".agents/skills").resolve(strict=True)
        folder = relative(location) if sep else Path(name)
        skills[name] = (base, folder)
        yield Path("skills") / name / "SKILL.md", select(base, folder / "SKILL.md")

    for spec in args.resource:
        name, _, location = spec.partition(":")
        if name not in skills:
            raise ValueError(f"请先通过 --skill 显式选择: {name}")
        base, folder = skills[name]
        path = relative(location)
        yield Path("skills") / name / path, select(base, folder / path)


def prepare(args):
    files = list(inputs(args))
    if not files:
        raise ValueError("至少需要一项 --file 或 --skill")
    directory = Path(tempfile.mkdtemp(prefix="gemini-task-"))
    upload = directory / "upload"
    manifest = []
    try:
        upload.mkdir()
        bundle = upload / "context.txt"
        for label, source in files:
            with open(source, "rb", opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW)) as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError(f"不是普通文件: {label}")
                data = stream.read()
            if args.format == "text":
                try:
                    body = data.decode("utf-8")
                except UnicodeDecodeError:
                    raise ValueError(f"{label} 非 UTF-8，请用 --format files 或 folder") from None
                if "\x00" in body:
                    raise ValueError(f"{label} 含二进制内容，请用 --format files 或 folder")
                with bundle.open("a", encoding="utf-8") as out:
                    out.write(f"===== BEGIN {label} =====\n{body}\n===== END {label} =====\n\n")
            else:
                target = upload / (label if args.format == "folder" else label.name)
                target.parent.mkdir(exist_ok=True, parents=True)
                with target.open("xb") as out:
                    out.write(data)
            manifest.append({"path": str(label), "bytes": len(data),
                             "sha256": hashlib.sha256(data).hexdigest()})
        receipt = directory / "manifest.json"
        receipt.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        targets = [upload] if args.format == "folder" else sorted(upload.iterdir())
        print(json.dumps({"manifest": str(receipt), "upload": list(map(str, targets))},
                         ensure_ascii=False, indent=2))
    except BaseException:
        shutil.rmtree(directory)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--file", action="append", default=[], metavar="RELATIVE_PATH")
    parser.add_argument("--skill", action="append", default=[], metavar="NAME[=PROJECT_DIR]")
    parser.add_argument("--resource", action="append", default=[], metavar="NAME:RELATIVE_PATH")
    parser.add_argument("--format", choices=("text", "files", "folder"), default="text")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        prepare(args)
    except (ValueError, OSError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()

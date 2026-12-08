"""生成不含真实凭据的确定性能力包。"""

from __future__ import annotations

import argparse
import io
import json
import zipfile
from pathlib import Path


def archive(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        for name, data in sorted(files.items()):
            info = zipfile.ZipInfo(name)
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            bundle.writestr(info, data.encode() if isinstance(data, str) else data)
    return buffer.getvalue()


def document(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def field_notes(version="1.0.0", *, change=None):
    prefix = "store/data/users/{user}/store_data/field-notes/"
    manifest = {
        "schema_version": 1, "id": "field-notes", "version": version, "name": "现场笔记（示例）",
        "primary_kind": "skill", "supported_scopes": ["user"], "compatibility": ">=2.1,<3",
        "permissions": [], "risk": "low", "license": "Apache-2.0",
        "components": [{"kind": "skill", "name": "field-notes", "scope": "user", "source": "components/notes.zip",
                        "target": "users/{user}/user_skills/user_create/field-notes"}],
        "questions_schema": "questions.json", "secret_questions_schema": "secret-questions.json",
        "config_targets": [{"id": "tone", "path": prefix + "settings.yaml", "key": "tone"}],
        "secrets": [{"id": "access_hint", "target": prefix + "private/answers.yaml", "key": "access_hint"}],
        "persistent_paths": [prefix],
    }
    if change:
        manifest.update(change)
    schema = {"type": "object", "additionalProperties": False}
    return archive({
        "kemo-package.json": document(manifest),
        "components/notes.zip": archive({"SKILL.md": f"# 现场笔记\n\n整理现场笔记，区分观察与推断。（示例 {version}）\n"}),
        "questions.json": document({**schema, "required": ["tone"],
                                    "properties": {"tone": {"type": "string", "x-ui": "text", "title": "笔记风格"}}}),
        "secret-questions.json": document({**schema, "properties": {"access_hint": {
            "type": "string", "x-ui": "secret", "write_only": True, "title": "仅用于演示的可选密钥字段",
        }}}),
    })


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    with args.output.open("xb") as handle:
        handle.write(field_notes())

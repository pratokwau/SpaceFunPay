"""Бэкап SpaceFunPay: zip с конфигом, данными, товарами и плагинами.

ВНИМАНИЕ: бэкап содержит golden_key, токен бота и товар на складах.
Храните файл как пароль и не пересылайте посторонним.
"""
from __future__ import annotations

import io
import zipfile
from pathlib import Path

BACKUP_DIRS = ("configs", "storage", "goods", "plugins")
MAX_BACKUP_BYTES = 50 * 1024 * 1024


def create_backup(base_dir: str | Path) -> bytes:
    base = Path(base_dir)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in BACKUP_DIRS:
            folder = base / name
            if not folder.is_dir():
                continue
            for path in sorted(folder.rglob("*")):
                if path.is_file() and "__pycache__" not in path.parts:
                    archive.write(path, path.relative_to(base).as_posix())
    return buffer.getvalue()


def restore_backup(base_dir: str | Path, data: bytes) -> tuple[bool, str]:
    """Восстановить бэкап поверх текущих данных.

    Восстанавливаются только configs/storage/goods/plugins; пути вне этих
    папок и с ``..`` отклоняются (zip-slip защита).
    """
    base = Path(base_dir).resolve()
    if len(data) > MAX_BACKUP_BYTES:
        return False, "Файл бэкапа больше 50 МБ."
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return False, "Файл не является zip-архивом бэкапа."
    restored = 0
    for info in archive.infolist():
        name = info.filename.replace("\\", "/")
        parts = [p for p in name.split("/") if p not in ("", ".")]
        if not parts or parts[0] not in BACKUP_DIRS or ".." in parts:
            continue
        if info.is_dir():
            continue
        target = (base.joinpath(*parts)).resolve()
        if base not in target.parents:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(archive.read(info))
        restored += 1
    if not restored:
        return False, "В архиве нет файлов SpaceFunPay (configs/storage/goods/plugins)."
    return True, f"Восстановлено файлов: {restored}. Перезапустите бота, чтобы применить."

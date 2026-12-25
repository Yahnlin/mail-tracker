"""Custom signature registry, label/alias lookup, and safe template resolution."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import MailConfig
from .io_utils import read_yaml

_INDEX_FILENAMES = ("signatures.yaml", "signatures_index.yaml")
_BUILTIN_SIGNATURES = ("zh", "en")


@dataclass(frozen=True)
class SignatureInfo:
    """Metadata for a signature template under templates/."""

    key: str
    file: str
    path: Path
    exists: bool
    label: str = ""
    aliases: tuple[str, ...] = ()
    notes: str = ""
    is_default: bool = False


def _is_safe_name(name: str) -> bool:
    if not name or name.startswith("."):
        return False
    if ".." in name or any(ch in name for ch in "/\\:\x00"):
        return False
    return True


def _confined_template_path(templates_dir: Path, filename: str) -> Path:
    clean = filename.strip()
    if not clean or clean.startswith(".") or any(ch in clean for ch in ":\x00"):
        raise ValueError(f"Unsafe signature template filename: {filename!r}")
    base = templates_dir.resolve()
    target = (templates_dir / clean).resolve()
    if not target.is_relative_to(base) or target.name.startswith("."):
        raise ValueError(f"Signature template path escapes templates directory: {filename!r}")
    return target


def _load_index(templates_dir: Path) -> tuple[str, dict[str, dict[str, Any]], Path | None]:
    for name in _INDEX_FILENAMES:
        index_path = templates_dir / name
        if not index_path.is_file():
            continue
        raw = read_yaml(index_path, default={})
        if not isinstance(raw, dict):
            return "", {}, index_path
        default_key = str(raw.get("default") or "").strip()
        raw_sigs = raw.get("signatures")
        entries: dict[str, dict[str, Any]] = {}
        if isinstance(raw_sigs, dict):
            for key, val in raw_sigs.items():
                skey = str(key).strip()
                if skey and isinstance(val, dict):
                    entries[skey] = val
        return default_key, entries, index_path
    return "", {}, None


def _parse_aliases(raw: Any) -> tuple[str, ...]:
    if isinstance(raw, str):
        return tuple(item.strip() for item in raw.split(",") if item.strip())
    if isinstance(raw, (list, tuple)):
        return tuple(str(item).strip() for item in raw if str(item).strip())
    return ()


def list_signatures(cfg: MailConfig) -> list[SignatureInfo]:
    """Return all registered and auto-discovered signature templates under templates/."""
    templates_dir = cfg.templates_dir
    index_default, indexed, _ = _load_index(templates_dir)
    effective_default = (cfg.default_signature or "").strip() or index_default or "zh"

    items: list[SignatureInfo] = []
    seen_files: set[str] = set()
    seen_keys: set[str] = set()

    for key, entry in indexed.items():
        filename = str(entry.get("file") or f"signature_{key}.md").strip()
        path = _confined_template_path(templates_dir, filename)
        label = str(entry.get("label") or "").strip()
        aliases = _parse_aliases(entry.get("aliases"))
        notes = str(entry.get("notes") or "").strip()
        is_default = effective_default.lower() in {
            key.lower(),
            *(a.lower() for a in aliases),
            *([] if not label else [label.lower()]),
        }
        items.append(
            SignatureInfo(
                key=key,
                file=filename,
                path=path,
                exists=path.is_file(),
                label=label,
                aliases=aliases,
                notes=notes,
                is_default=is_default,
            )
        )
        seen_files.add(path.name.casefold())
        seen_keys.add(key.casefold())

    if templates_dir.is_dir():
        for md_file in sorted(templates_dir.iterdir(), key=lambda p: p.name.casefold()):
            if not md_file.is_file() or md_file.suffix.lower() != ".md":
                continue
            if md_file.name.startswith(".") or md_file.name.casefold() in seen_files:
                continue
            stem = md_file.stem
            key = stem[len("signature_") :] if stem.lower().startswith("signature_") and len(stem) > len("signature_") else stem
            if key.casefold() in seen_keys:
                key = stem
            items.append(
                SignatureInfo(
                    key=key,
                    file=md_file.name,
                    path=md_file.resolve(),
                    exists=True,
                    is_default=effective_default.lower() in {key.lower(), stem.lower()},
                )
            )
            seen_files.add(md_file.name.casefold())
            seen_keys.add(key.casefold())

    return items


def resolve_signature(
    cfg: MailConfig,
    requested: str | None = None,
    *,
    strict_missing_custom: bool = True,
) -> tuple[str, Path | None]:
    """Resolve a signature by key, label, alias, or filename under templates/.

    Returns ``(canonical_key, template_path_or_none)``.
    """
    index_default, _, _ = _load_index(cfg.templates_dir)
    effective = (
        (requested or "").strip()
        or (cfg.default_signature or "").strip()
        or index_default
        or "zh"
    )
    lower = effective.lower()
    if lower == "none":
        return "none", None

    signatures = list_signatures(cfg)
    for info in signatures:
        candidates = {
            info.key.lower(),
            info.file.lower(),
            Path(info.file).stem.lower(),
            *(a.lower() for a in info.aliases),
        }
        if info.label:
            candidates.add(info.label.lower())
        if lower in candidates:
            return info.key, info.path

    if _is_safe_name(effective):
        base_candidates = [f"signature_{effective}.md", f"{effective}.md"]
        if lower.endswith(".md"):
            base_candidates.append(effective)
        for filename in base_candidates:
            candidate = _confined_template_path(cfg.templates_dir, filename)
            if candidate.is_file():
                key = effective[:-3] if lower.endswith(".md") else effective
                return key, candidate

    if lower in _BUILTIN_SIGNATURES:
        return lower, cfg.templates_dir / f"signature_{lower}.md"

    if strict_missing_custom:
        available = [
            f"{info.key} ({info.label})" if info.label else info.key
            for info in signatures
        ]
        for builtin in _BUILTIN_SIGNATURES:
            if not any(info.key.lower() == builtin for info in signatures):
                available.append(builtin)
        available.append("none")
        raise ValueError(
            f"Unknown signature {effective!r}. Available signatures: {', '.join(available)}"
        )
    return effective, None

"""Atomic optimistic concurrency and line-level 3-way merge for TextDocument edits."""

from __future__ import annotations

from difflib import SequenceMatcher

from django.db import transaction

from .models import DocumentRevision, TextDocument, WorkspaceMember

MAX_STORED_REVISIONS = 40


def three_way_line_merge(base: str, server: str, client: str) -> tuple[bool, str]:
    """Merge non-overlapping line edits cleanly; return (ok, merged_text)."""
    if client == base:
        return True, server
    if server == base or client == server:
        return True, client

    base_lines = base.splitlines(keepends=True)
    server_lines = server.splitlines(keepends=True)
    client_lines = client.splitlines(keepends=True)

    def _ops(target_lines: list[str]) -> list[tuple[int, int, list[str]]]:
        matcher = SequenceMatcher(None, base_lines, target_lines, autojunk=False)
        return [
            (i1, i2, target_lines[j1:j2])
            for tag, i1, i2, j1, j2 in matcher.get_opcodes()
            if tag != "equal"
        ]

    server_ops = _ops(server_lines)
    client_ops = _ops(client_lines)

    # Reject overlapping edits unless identical, to prevent silent data loss
    for s1, s2, s_rep in server_ops:
        for c1, c2, c_rep in client_ops:
            # Two insertions at exact same point collide unless identical
            if s1 == s2 and c1 == c2 and s1 == c1:
                if s_rep != c_rep:
                    return False, server
                continue
            # Replacement/deletion overlapping another op
            if max(s1, c1) < min(s2, c2) or (s1 == s2 and c1 < s1 < c2) or (c1 == c2 and s1 < c1 < s2):
                if not (s1 == c1 and s2 == c2 and s_rep == c_rep):
                    return False, server

    combined = sorted(
        [(s1, s2, s_rep, "s") for s1, s2, s_rep in server_ops]
        + [(c1, c2, c_rep, "c") for c1, c2, c_rep in client_ops],
        key=lambda op: (op[0], op[1]),
    )

    out: list[str] = []
    cursor = 0
    idx = 0
    while idx < len(combined):
        i1, i2, rep, _ = combined[idx]
        # Skip duplicate identical edit already emitted
        if i1 < cursor:
            idx += 1
            continue
        out.extend(base_lines[cursor:i1])
        out.extend(rep)
        cursor = i2
        # Skip exact twin edit if both server & client wrote identical lines
        if (
            idx + 1 < len(combined)
            and combined[idx + 1][0] == i1
            and combined[idx + 1][1] == i2
            and combined[idx + 1][2] == rep
        ):
            idx += 2
        else:
            idx += 1

    out.extend(base_lines[cursor:])
    return True, "".join(out)


def _prune_old_revisions(doc: TextDocument) -> None:
    stale_ids = list(
        DocumentRevision.objects.filter(document=doc)
        .order_by("-version", "-created_at")
        .values_list("id", flat=True)[MAX_STORED_REVISIONS:]
    )
    if stale_ids:
        DocumentRevision.objects.filter(id__in=stale_ids).delete()


def apply_document_edit(
    *,
    workspace_id: str,
    doc_id: str,
    member: WorkspaceMember,
    new_content: str | None = None,
    new_title: str | None = None,
    base_version: int | None = None,
    force_snapshot: bool = False,
) -> dict | None:
    """Apply a document edit atomically with conflict detection and 3-way auto-merge."""
    parsed_base: int | None = None
    if base_version is not None:
        try:
            parsed_base = int(base_version)
        except (TypeError, ValueError):
            parsed_base = None

    with transaction.atomic():
        doc = (
            TextDocument.objects.select_for_update()
            .filter(id=doc_id, workspace_id=workspace_id)
            .first()
        )
        if doc is None:
            return None

        title_changed = False
        if isinstance(new_title, str) and new_title.strip():
            cleaned_title = new_title.strip()[:120]
            if cleaned_title != doc.title:
                doc.title = cleaned_title
                title_changed = True

        if new_content is None:
            if not title_changed:
                return {
                    "status": "unchanged",
                    "doc": doc,
                    "changed": False,
                    "merged": False,
                    "conflict": False,
                }
            doc.version += 1
            doc.updated_by = member
            doc.save(update_fields=["title", "version", "updated_by", "updated_at"])
            return {
                "status": "saved",
                "doc": doc,
                "changed": True,
                "merged": False,
                "conflict": False,
            }

        if new_content == doc.content and not title_changed:
            return {
                "status": "unchanged",
                "doc": doc,
                "changed": False,
                "merged": False,
                "conflict": False,
            }

        merged = False
        final_content = new_content

        if parsed_base is not None and parsed_base < doc.version:
            base_rev = (
                DocumentRevision.objects.filter(document=doc, version=parsed_base)
                .order_by("-created_at")
                .first()
            )
            if base_rev is None:
                return {
                    "status": "conflict",
                    "doc": doc,
                    "changed": False,
                    "merged": False,
                    "conflict": True,
                }
            ok, merged_text = three_way_line_merge(base_rev.content, doc.content, new_content)
            if not ok:
                return {
                    "status": "conflict",
                    "doc": doc,
                    "changed": False,
                    "merged": False,
                    "conflict": True,
                }
            final_content = merged_text
            merged = final_content != new_content

        if final_content == doc.content and not title_changed:
            return {
                "status": "unchanged",
                "doc": doc,
                "changed": False,
                "merged": merged,
                "conflict": False,
            }

        doc.content = final_content
        doc.version += 1
        doc.updated_by = member
        save_fields = ["content", "version", "updated_by", "updated_at"]
        if title_changed:
            save_fields.append("title")
        doc.save(update_fields=save_fields)

        DocumentRevision.objects.create(
            document=doc,
            content=doc.content,
            version=doc.version,
            author=member,
        )
        _prune_old_revisions(doc)

        return {
            "status": "saved",
            "doc": doc,
            "changed": True,
            "merged": merged,
            "conflict": False,
        }

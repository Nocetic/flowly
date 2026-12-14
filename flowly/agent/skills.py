"""Skills loader for agent capabilities."""

import json
import logging
import os
import re
import tempfile
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Default builtin skills directory (relative to this file)
BUILTIN_SKILLS_DIR = Path(__file__).parent.parent / "skills"


def _resolve_plugin_skill(qualified_name: str) -> Path | None:
    """Look up a plugin-namespaced skill (``"plugin:bare_name"``).

    Plugin skills are NOT enumerated in the regular skills index — they
    are explicit-load only via :func:`skill_view`.  Returns ``None`` if
    the plugin manager is not initialised (CLI/standalone usage) or if
    the qualified name is unknown.
    """
    try:
        from flowly.plugins import get_plugin_manager
        mgr = get_plugin_manager()
    except RuntimeError:
        return None
    return mgr.find_plugin_skill(qualified_name)

# Managed skills directory (installed via flowly-hub)
def _managed_skills_dir() -> Path:
    from flowly.profile import get_flowly_home
    return get_flowly_home() / "skills"

MANAGED_SKILLS_DIR = None  # resolved via _managed_skills_dir()


# ---------------------------------------------------------------------------
# Skills prompt cache — two tiers
# ---------------------------------------------------------------------------
#
# Tier 1 — In-process LRU on the rendered XML, keyed by (dirs + the
# SKILL.md manifest + available_tools + the message it was ranked for).
# Serves repeat calls within a session.
#
# Tier 2 — Disk snapshot of parsed skill metadata at
# ``~/.flowly/.skills_prompt_snapshot.json``. Cold path on the FIRST
# call of a session (LRU empty); reads + JSON parse + manifest match
# is much cheaper than re-walking the three skill directories and
# re-parsing every SKILL.md frontmatter. Survives Flowly restarts.
#
# Snapshot contains METADATA (skill_name, source, description,
# flowly_meta), not the rendered XML — same metadata is
# valid regardless of ``available_tools``, so a single snapshot
# entry serves every LRU variant for the same on-disk skill set. The
# LRU then handles the filter+render layer on top.
#
# Neither tier remembers whether a skill can run. That depends on the
# computer (is its command line tool installed, is its variable set), not on
# any SKILL.md, so it is asked again on every call: an answer kept in the
# snapshot outlived the tool being installed, across restarts.
#
# Cache invalidation:
#   - Any SKILL.md added, removed, or changed in mtime or size → manifest
#     mismatch → both tiers miss, cold path runs, snapshot rewritten. The
#     LRU used to be checked against nothing, so a skill written during a
#     session stayed out of the index for a message it had already ranked.
#   - Schema version bump (``_SKILLS_SNAPSHOT_VERSION``) → snapshot
#     ignored, rewritten with new shape. Use this when changing the
#     entry schema.
#
# Failure handling: every disk operation is best-effort. A corrupt /
# unreadable / unwriteable snapshot file degrades gracefully to the
# pre-snapshot cold-path behaviour. The Tier 1 LRU is unaffected.

_SKILLS_PROMPT_CACHE: OrderedDict = OrderedDict()
_SKILLS_PROMPT_CACHE_MAX = 8

# How much of one description the budgeted index shows.  The budget decides
# between these two: every skill gets the floor first, then the rest of the
# budget is shared out, up to the ceiling.
_DESCRIPTION_FLOOR = 60
_DESCRIPTION_CEILING = 300


def _shorten(text: str, limit: int) -> str:
    """``text`` in at most ``limit`` characters, cut after a whole word."""
    if len(text) <= limit:
        return text
    room = max(1, limit - 1)
    head = text[:room]
    if text[room] != " ":
        space = head.rfind(" ")
        if space >= room // 2:
            head = head[:space]
    return head.rstrip(" .,;:(\u2014\u2013-") + "\u2026"

_SKILLS_SNAPSHOT_VERSION = 2
_SKILLS_SNAPSHOT_LOCK = threading.Lock()


def _skills_snapshot_path() -> Path:
    """Resolve the disk snapshot location lazily.

    Resolved per-call (not cached at import time) because
    ``get_flowly_home()`` depends on the active profile, which the
    CLI may switch via ``-p`` after import.
    """
    from flowly.profile import get_flowly_home
    return get_flowly_home() / ".skills_prompt_snapshot.json"


def _atomic_json_write(path: Path, payload: Any) -> None:
    """Write *payload* as JSON to *path* via a temp-file + rename.

    Atomic in the POSIX sense: readers see either the old file or
    the new file, never a partial write. The temp file lives in the
    same directory so the final rename is on the same filesystem.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=path.name + ".",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp_path, path)
        try:
            from flowly.utils.file_security import secure_file
            secure_file(path)  # POSIX chmod; real owner-only ACL on Windows
        except OSError:
            pass
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def clear_skills_snapshot(*, clear_lru: bool = True) -> None:
    """Drop both cache tiers. Public helper for tests + ``flowly``
    debug commands.

    Args:
        clear_lru: When True (default), also wipe the in-process LRU
            so the next ``build_skills_summary`` rebuilds from
            filesystem. When False, only the disk snapshot is removed —
            useful when the LRU is known good and we just want to
            force a snapshot regeneration on next miss.
    """
    if clear_lru:
        _SKILLS_PROMPT_CACHE.clear()
    try:
        _skills_snapshot_path().unlink(missing_ok=True)
    except OSError as e:
        logger.debug("could not remove skills snapshot: %s", e)


class SkillsLoader:
    """
    Loader for agent skills.

    Skills are markdown files (SKILL.md) that teach the agent how to use
    specific tools or perform certain tasks.

    Loading priority (highest to lowest):
    1. Workspace skills (<workspace>/skills/)
    2. Managed skills (~/.flowly/skills/) - the agent's built-in copies,
       marketplace installs and its own
    3. Builtin skills (bundled with package) - only a built-in the agent's
       folder has not taken over yet (``flowly.skills.state``): one the owner
       removed stays removed

    A skill the agent turned off is left out of everything it reads unless
    ``include_disabled`` asks for it (the apps' list shows it, switched off).
    """

    def __init__(
        self,
        workspace: Path,
        builtin_skills_dir: Path | None = None,
        managed_skills_dir: Path | None = None,
    ):
        self.workspace = workspace
        self.workspace_skills = workspace / "skills"
        # Profile-directory discovery happens in the host process, where
        # FLOWLY_HOME intentionally remains bound to the default profile. An
        # explicit managed directory lets that read-only control plane inspect
        # another profile without mutating process-global environment state.
        self.managed_skills = managed_skills_dir or _managed_skills_dir()
        self.builtin_skills = builtin_skills_dir or BUILTIN_SKILLS_DIR
    
    def list_skills(
        self,
        filter_unavailable: bool = True,
        *,
        include_disabled: bool = False,
    ) -> list[dict[str, str]]:
        """
        List all available skills.

        Args:
            filter_unavailable: If True, filter out skills with unmet requirements.
            include_disabled: Also list the skills this agent turned off.

        Returns:
            List of skill info dicts with 'name', 'path', 'source'.
        """
        from flowly.skills import state

        skills = []

        # Workspace skills (highest priority)
        if self.workspace_skills.exists():
            for skill_dir in self.workspace_skills.iterdir():
                if skill_dir.is_dir() and not skill_dir.name.startswith("."):
                    skill_file = skill_dir / "SKILL.md"
                    if skill_file.exists():
                        skills.append({"name": skill_dir.name, "path": str(skill_file), "source": "workspace"})

        # Managed skills (installed via flowly-hub)
        if self.managed_skills.exists():
            for skill_dir in self.managed_skills.iterdir():
                if skill_dir.is_dir() and not skill_dir.name.startswith("."):
                    skill_file = skill_dir / "SKILL.md"
                    if skill_file.exists() and not any(s["name"] == skill_dir.name for s in skills):
                        skills.append({"name": skill_dir.name, "path": str(skill_file), "source": "managed"})

        # Built-in skills
        if self.builtin_skills and self.builtin_skills.exists():
            for skill_dir in self.builtin_skills.iterdir():
                if skill_dir.is_dir() and not skill_dir.name.startswith("."):
                    skill_file = skill_dir / "SKILL.md"
                    if (
                        skill_file.exists()
                        and not any(s["name"] == skill_dir.name for s in skills)
                        and state.builtin_loads_from_package(self.managed_skills, skill_dir.name)
                    ):
                        skills.append({"name": skill_dir.name, "path": str(skill_file), "source": "builtin"})

        if not include_disabled:
            off = state.disabled(self.managed_skills)
            if off:
                skills = [s for s in skills if s["name"] not in off]

        # Filter by requirements
        if filter_unavailable:
            return [s for s in skills if self._check_requirements(self._get_skill_meta(s["name"]))]
        return skills
    
    def load_skill(self, name: str) -> str | None:
        """
        Load a skill by name.

        Args:
            name: Skill name (directory name) or qualified plugin skill
                  (``"<plugin>:<bare_name>"``).

        Returns:
            Skill content or None if not found (or turned off).
        """
        # Plugin-namespaced lookup (highest precedence — explicit).
        if ":" in name:
            plugin_skill_path = _resolve_plugin_skill(name)
            if plugin_skill_path is not None:
                return plugin_skill_path.read_text(encoding="utf-8")
            return None

        skill_file = self.skill_file(name)
        return skill_file.read_text(encoding="utf-8") if skill_file else None

    def skill_file(self, name: str, *, include_disabled: bool = False) -> Path | None:
        """The SKILL.md the agent loads for *name*, in priority order (None: none, or off)."""
        from flowly.skills import state

        if not name or "/" in name or "\\" in name or name.startswith("."):
            return None
        if not include_disabled and name in state.disabled(self.managed_skills):
            return None
        workspace_skill = self.workspace_skills / name / "SKILL.md"
        if workspace_skill.exists():
            return workspace_skill
        managed_skill = self.managed_skills / name / "SKILL.md"
        if managed_skill.exists():
            return managed_skill
        if self.builtin_skills and state.builtin_loads_from_package(self.managed_skills, name):
            builtin_skill = self.builtin_skills / name / "SKILL.md"
            if builtin_skill.exists():
                return builtin_skill
        return None
    
    def load_skills_for_context(self, skill_names: list[str]) -> str:
        """
        Load specific skills for inclusion in agent context.
        
        Args:
            skill_names: List of skill names to load.
        
        Returns:
            Formatted skills content.
        """
        parts = []
        for name in skill_names:
            content = self.load_skill(name)
            if content:
                content = self._strip_frontmatter(content)
                parts.append(f"### Skill: {name}\n\n{content}")
        
        return "\n\n---\n\n".join(parts) if parts else ""
    
    # ── Disk snapshot helpers ─────────────────────────────────────────

    def _skill_search_roots(self) -> list[tuple[str, Path]]:
        """Return the (source_tag, root_dir) pairs to scan, in priority order.

        Source tags double as namespace prefixes in the manifest so
        two SKILL.md files with the same relative path but in
        different source dirs (rare but possible) don't collide on
        the same manifest key. ``self.builtin_skills`` may be ``None``
        in some test constructions; filter those out.
        """
        candidates: list[tuple[str, Path | None]] = [
            ("workspace", self.workspace_skills),
            ("managed", self.managed_skills),
            ("builtin", self.builtin_skills),
        ]
        return [(tag, root) for tag, root in candidates if root is not None]

    def _build_skills_manifest(self) -> dict[str, list[int]]:
        """Build an mtime/size manifest across every SKILL.md the
        loader can see.

        Manifest keys are ``"<source>:<rel_path>"`` so the same
        relative path under workspace vs builtin produces distinct
        entries. Values are ``[mtime_ns, size]`` — the same shape as
        the underlying ``stat`` result, JSON-serialisable, and
        sufficient to detect any content change (or even a touch).
        Unreadable files are silently skipped (the cold path will
        rediscover them and either fail or fall back gracefully).
        """
        manifest: dict[str, list[int]] = {}
        for source, root in self._skill_search_roots():
            if not root or not root.exists():
                continue
            for skill_file in root.rglob("SKILL.md"):
                # Skip dot-dirs (.archive, .usage.json siblings, backups).
                if any(part.startswith(".") for part in skill_file.relative_to(root).parts):
                    continue
                try:
                    st = skill_file.stat()
                except OSError:
                    continue
                try:
                    rel = skill_file.relative_to(root)
                except ValueError:
                    continue
                manifest[f"{source}:{rel}"] = [st.st_mtime_ns, st.st_size]
        # Removing a built-in or turning a skill off changes what the agent
        # sees without touching any SKILL.md it still has.
        from flowly.skills import state

        manifest["@state"] = state.cache_key(self.managed_skills)
        return manifest

    def _load_disk_snapshot(self, current: dict | None = None) -> dict | None:
        """Read the disk snapshot if it exists and is still fresh.

        *current* is the manifest to hold it against (built here when not given).

        Returns the snapshot dict on a manifest match, or ``None``
        on any failure path (missing file, JSON corruption, version
        bump, manifest drift). Caller treats ``None`` as "cold path
        needed".
        """
        path = _skills_snapshot_path()
        if not path.exists():
            return None
        try:
            snapshot = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            logger.debug("skills snapshot read failed: %s", e)
            return None
        if not isinstance(snapshot, dict):
            return None
        if snapshot.get("version") != _SKILLS_SNAPSHOT_VERSION:
            return None
        if current is None:
            current = self._build_skills_manifest()
        if snapshot.get("manifest") != current:
            return None
        return snapshot

    def _write_disk_snapshot(
        self,
        manifest: dict[str, list[int]],
        entries: list[dict],
    ) -> None:
        """Persist *entries* + *manifest* to the disk snapshot.

        Best-effort: a failed write (full disk, missing parent dir,
        permission denied) is logged at debug and swallowed. Wrapped
        in a process-wide lock to avoid two ``build_skills_summary``
        calls racing to write the same file from different threads.
        """
        payload = {
            "version": _SKILLS_SNAPSHOT_VERSION,
            "manifest": manifest,
            "entries": entries,
        }
        path = _skills_snapshot_path()
        with _SKILLS_SNAPSHOT_LOCK:
            try:
                _atomic_json_write(path, payload)
            except Exception as e:
                logger.debug("skills snapshot write failed: %s", e)

    def _scan_skill_entries(self) -> list[dict]:
        """Cold path — walk the filesystem and produce snapshot entries.

        One entry per visible skill (workspace > managed > builtin
        priority handled exactly as ``list_skills``). Each entry
        carries what a SKILL.md says (name, source, path, description,
        flowly metadata) so the renderer can run from cached entries
        without re-reading any SKILL.md. Whether the skill can run here
        is not in it: ``_with_readiness`` asks that on every call.
        """
        home = os.path.expanduser("~")
        entries: list[dict] = []
        for skill in self.list_skills(filter_unavailable=False):
            name = skill["name"]
            raw_path = skill["path"]
            # Collapse home prefix to ~ so the snapshot — and the XML
            # rendered from it — is portable across machines and
            # doesn't leak the OS username into prompt caches.
            display_path = (
                "~" + raw_path[len(home):]
                if raw_path.startswith(home)
                else raw_path
            )
            entries.append({
                "name": name,
                "source": skill["source"],
                "path": display_path,
                "description": self._get_skill_description(name),
                "skill_meta": self._get_skill_meta(name),
            })
        return entries

    def _readiness(self, entries: list[dict]) -> tuple[tuple[bool, str], ...]:
        """For each entry: can the skill run on this computer now, and what is missing."""
        answers = []
        for entry in entries:
            skill_meta = entry.get("skill_meta") or {}
            available = self._check_requirements(skill_meta)
            answers.append((available, "" if available else self._get_missing_requirements(skill_meta)))
        return tuple(answers)

    @staticmethod
    def _with_readiness(entries: list[dict], readiness: tuple[tuple[bool, str], ...]) -> list[dict]:
        """The entries as the renderer reads them, with today's answer on each."""
        return [
            {**entry, "available": available, "missing": missing}
            for entry, (available, missing) in zip(entries, readiness)
        ]

    def _render_skills_xml(
        self,
        entries: list[dict],
        available_tools: set[str] | None,
        *,
        max_chars: int | None = None,
        intent_text: str = "",
    ) -> str:
        """Render the ``<skills>`` XML from snapshot entries.

        Cheap — pure string assembly, no I/O, no parsing. Filter is
        applied here so a single snapshot serves every value of
        ``available_tools`` the LRU sees.
        """
        def escape_xml(s: str) -> str:
            return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

        def truncate_desc(desc: str, max_len: int = 60) -> str:
            if len(desc) <= max_len:
                return desc
            return desc[:max_len - 3] + "..."

        visible_entries = []
        for entry in entries:
            skill_meta = entry.get("skill_meta") or {}
            if available_tools and not self._skill_should_show(skill_meta, available_tools):
                continue
            visible_entries.append(entry)

        # Backward-compatible full renderer for diagnostics, tests, and callers
        # that explicitly request the legacy catalog.  Production supplies a
        # budget and receives the progressive form below.
        if max_chars is None:
            lines = ["<skills>"]
            for entry in visible_entries:
                available = bool(entry.get("available", True))
                name = escape_xml(entry["name"])
                desc = truncate_desc(escape_xml(entry.get("description") or name))
                path = escape_xml(entry["path"])
                lines.append(f"  <skill available=\"{str(available).lower()}\">")
                lines.append(f"    <name>{name}</name>")
                lines.append(f"    <description>{desc}</description>")
                lines.append(f"    <location>{path}</location>")
                if not available:
                    missing = entry.get("missing") or ""
                    if missing:
                        lines.append(f"    <requires>{escape_xml(missing)}</requires>")
                lines.append("  </skill>")
            lines.append("</skills>")
            return "\n".join(lines)

        if not visible_entries:
            return ""

        # Budgeted form: every skill is named, and the budget is spent on
        # descriptions, most of it on the skills the message is about.
        # Full bodies remain behind skill_view.  Ranking is deterministic and
        # lexical so this adds no model/embedding request.
        def terms(text: str) -> set[str]:
            return {
                token
                for token in re.findall(r"[a-z0-9_+.-]{2,}", text.lower())
                if token not in {
                    "the", "and", "for", "with", "from", "this", "that",
                    "use", "when", "skill", "bir", "ile", "için", "olan",
                }
            }

        query_terms = terms(intent_text)

        def relevance(indexed: tuple[int, dict]) -> tuple[float, int]:
            index, entry = indexed
            if not query_terms:
                return (0.0, -index)
            name_text = str(entry.get("name") or "").lower()
            desc_text = str(entry.get("description") or "").lower()
            meta = entry.get("skill_meta") or {}
            meta_text = " ".join([
                str(meta.get("category") or ""),
                *[str(tag) for tag in (meta.get("tags") or [])],
            ]).lower()
            name_terms = terms(name_text)
            desc_terms = terms(desc_text)
            meta_terms = terms(meta_text)
            score = 12.0 * len(query_terms & name_terms)
            score += 4.0 * len(query_terms & meta_terms)
            score += 2.0 * len(query_terms & desc_terms)
            if name_text and name_text in intent_text.lower():
                score += 40.0
            return (score, -index)

        scored = sorted(enumerate(visible_entries), key=relevance, reverse=True)
        ranked = [position for position, _ in scored]
        matched = [position for position, entry in scored if relevance((position, entry))[0] > 0]
        about = set(matched)

        def attribute(value: str) -> str:
            return escape_xml(value).replace('"', "&quot;")

        names = [escape_xml(str(entry["name"])) for entry in visible_entries]
        header = f"<skills count=\"{len(visible_entries)}\">"
        footer = "</skills>"

        def index_line(listed: list[str], *, truncated: bool = False) -> str:
            mark = " truncated=\"true\"" if truncated else ""
            return f"  <skill_index{mark}>" + " | ".join(listed) + "</skill_index>"

        # Extremely large private libraries can exceed even the whole budget
        # with names alone.  Mark the index as truncated; skill_view(search/list)
        # remains the lossless fallback and is advertised in its tool schema.
        if len("\n".join([header, index_line(names), footer])) > max_chars:
            allowance = max(0, max_chars - len(header) - len(footer) - 80)
            compact = " | ".join(names)
            compact = compact[:allowance].rsplit(" | ", 1)[0]
            return "\n".join([
                header,
                index_line([compact], truncated=True),
                footer,
            ])[:max_chars]

        def line(position: int, limit: int) -> str:
            entry = visible_entries[position]
            name = str(entry["name"])
            opening = f"  <skill name=\"{attribute(name)}\""
            if not entry.get("available", True):
                opening += " available=\"false\""
                missing = entry.get("missing") or ""
                if missing:
                    opening += f" requires=\"{attribute(str(missing))}\""
            described = _shorten(str(entry.get("description") or name), limit)
            return f"{opening}>{escape_xml(described)}</skill>"

        def whole(position: int) -> int:
            entry = visible_entries[position]
            return len(str(entry.get("description") or entry["name"]))

        # One line per skill, so the budget goes to descriptions rather than
        # to markup.  A skill is named once: on its own line, or in the index
        # of the ones that got no line.  ``limits`` is how much of each
        # description is shown.
        limits: dict[int, int] = {}

        def cost(position: int, limit: int) -> int:
            return len(line(position, limit)) + 1

        def widest(fits, low: int, high: int) -> int:
            """The largest limit in [low, high] that still fits; ``low`` does."""
            while low < high:
                middle = (low + high + 1) // 2
                if fits(middle):
                    low = middle
                else:
                    high = middle - 1
            return low

        # 1. Everyone gets the floor, best match first.  Whoever does not fit
        #    even so stays in the index by name.
        spent = len("\n".join([header, index_line(names), footer]))
        listed_count = len(names)
        for position in ranked:
            # Leaving the index gives back the name and its separator, or the
            # whole index line when this was the last name in it.
            if listed_count > 1:
                refund = len(names[position]) + 3
            else:
                refund = len(index_line([names[position]])) + 1
            change = cost(position, _DESCRIPTION_FLOOR) - refund
            if spent + change > max_chars:
                continue
            limits[position] = _DESCRIPTION_FLOOR
            spent += change
            listed_count -= 1

        # 2. What is left goes first to the skills the message is about,
        #    best match first, each up to the ceiling.
        for position in matched:
            if position not in limits:
                continue
            top = min(_DESCRIPTION_CEILING, whole(position))
            if top <= limits[position]:
                continue
            without = spent - cost(position, limits[position])
            limits[position] = widest(
                lambda limit, position=position, without=without: (
                    without + cost(position, limit) <= max_chars
                ),
                limits[position], top,
            )
            spent = without + cost(position, limits[position])

        # 3. The rest share what remains evenly: one limit for all of them.
        others = [position for position in limits if position not in about]
        if others:
            top = min(_DESCRIPTION_CEILING, max(whole(position) for position in others))
            if top > _DESCRIPTION_FLOOR:
                without = spent - sum(cost(position, limits[position]) for position in others)
                shared = widest(
                    lambda limit: (
                        without + sum(cost(position, limit) for position in others) <= max_chars
                    ),
                    _DESCRIPTION_FLOOR, top,
                )
                limits.update({position: shared for position in others})

        lines = [header]
        lines.extend(line(position, limits[position]) for position in ranked if position in limits)
        listed = [names[position] for position in range(len(names)) if position not in limits]
        if listed:
            lines.append(index_line(listed))
        lines.append(footer)
        return "\n".join(lines)

    def build_skills_summary(
        self,
        available_tools: set[str] | None = None,
        *,
        max_chars: int | None = None,
        intent_text: str = "",
    ) -> str:
        """Build XML summary of skills with caching and conditional activation.

        Two-tier cache (see module docstring at top of file):

          1. **In-process LRU** keyed by (dirs + SKILL.md manifest +
             available_tools + the message ranked for) returns the
             rendered XML, once it has checked that every skill can
             still (or still cannot) run on this computer.
          2. **Disk snapshot** at ``~/.flowly/.skills_prompt_snapshot.json``
             serves the cold path — saves a full filesystem walk +
             frontmatter parse on every Flowly restart, which used to
             cost ~100-200ms on the first turn of a session.

        With ``max_chars`` the index is one line per skill and the budget
        sets how much of each description is shown (60 to 300 characters,
        more for the skills ``intent_text`` is about).  Without it the
        caller gets the older catalog, descriptions cut at 60.
        Skills filtered by conditional activation (``requires_tools``,
        ``fallback_for_tools``).
        """
        # ── Tier 1: in-process LRU ────────────────────────────────────
        # The manifest (every SKILL.md's mtime and size, plus what the agent
        # removed or turned off) is part of the key: a skill created, edited
        # or deleted since misses here and is read again.
        manifest = self._build_skills_manifest()
        cache_key = (
            str(self.workspace_skills),
            str(self.managed_skills),
            str(self.builtin_skills),
            json.dumps(manifest, sort_keys=True),
            tuple(sorted(available_tools)) if available_tools else (),
            max_chars,
            intent_text[:500].lower() if max_chars is not None else "",
        )
        cached = _SKILLS_PROMPT_CACHE.get(cache_key)
        if cached is not None:
            result, entries, readiness = cached
            if self._readiness(entries) == readiness:
                _SKILLS_PROMPT_CACHE.move_to_end(cache_key)
                return result

        # ── Tier 2: disk snapshot ─────────────────────────────────────
        snapshot = self._load_disk_snapshot(manifest)
        if snapshot is not None:
            entries = snapshot.get("entries") or []
        else:
            # ── Cold path: filesystem scan ────────────────────────────
            # Stored under the manifest taken before the scan: a file that
            # changed in between makes the next call scan again, never trust
            # entries older than the manifest beside them.
            entries = self._scan_skill_entries()
            if entries:
                self._write_disk_snapshot(manifest, entries)

        if not entries:
            return ""

        readiness = self._readiness(entries)
        result = self._render_skills_xml(
            self._with_readiness(entries, readiness),
            available_tools,
            max_chars=max_chars,
            intent_text=intent_text,
        )

        # Save to LRU
        _SKILLS_PROMPT_CACHE[cache_key] = (result, entries, readiness)
        if len(_SKILLS_PROMPT_CACHE) > _SKILLS_PROMPT_CACHE_MAX:
            _SKILLS_PROMPT_CACHE.popitem(last=False)

        return result

    @staticmethod
    def _skill_should_show(meta: dict, available_tools: set[str]) -> bool:
        """Check conditional activation rules.

        Skills can declare ``requires_tools`` (hide unless all listed
        tools are available) and ``fallback_for_tools`` (hide when
        any listed tool IS available — the skill is a fallback for
        when they aren't).
        """
        requires = meta.get("requires_tools", [])
        fallback = meta.get("fallback_for_tools", [])

        for t in requires:
            if t not in available_tools:
                return False
        for t in fallback:
            if t in available_tools:
                return False
        return True
    
    def _get_missing_requirements(self, skill_meta: dict) -> str:
        """Get a description of missing requirements."""
        from flowly.skills import frontmatter

        return ", ".join(frontmatter.missing_requirements(skill_meta))

    def _get_skill_description(self, name: str) -> str:
        """Get the description of a skill from its frontmatter."""
        meta = self.get_skill_metadata(name)
        if meta and meta.get("description"):
            return meta["description"]
        return name  # Fallback to skill name
    
    def _strip_frontmatter(self, content: str) -> str:
        """Remove YAML frontmatter from markdown content."""
        if content.startswith("---"):
            match = re.match(r"^---\n.*?\n---\n", content, re.DOTALL)
            if match:
                return content[match.end():].strip()
        return content
    
    def _check_requirements(self, skill_meta: dict) -> bool:
        """Check if skill requirements are met (bins, env vars, OS)."""
        from flowly.skills import frontmatter

        return frontmatter.readiness(skill_meta)[0] == frontmatter.AVAILABLE

    def _get_skill_meta(self, name: str) -> dict:
        """Get flowly metadata for a skill (cached in frontmatter)."""
        from flowly.skills import frontmatter

        return frontmatter.flowly_meta(self.get_skill_metadata(name) or {})

    def get_always_skills(self) -> list[str]:
        """Skills loaded whole into every prompt: those Flowly ships as ``always``.

        ``always`` puts a skill's whole text in every turn, so it is a
        property of what Flowly ships, read from the package's own copy. A
        skill written in a conversation, installed from anywhere or put in the
        workspace cannot give it to itself; nor can a workspace copy that takes
        a shipped skill's name. The managed copy of a shipped skill keeps it,
        also when the owner has edited that copy.
        """
        from flowly.skills import frontmatter

        result = []
        for s in self.list_skills(filter_unavailable=True):
            if s["source"] not in ("builtin", "managed") or not self.builtin_skills:
                continue
            shipped = self.builtin_skills / s["name"] / "SKILL.md"
            if not shipped.is_file():
                continue
            try:
                meta, _ = frontmatter.parse(shipped.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError):
                continue
            if frontmatter.flowly_meta(meta).get("always") or meta.get("always"):
                result.append(s["name"])
        return result
    
    def get_skill_metadata(self, name: str) -> dict | None:
        """
        Get metadata from a skill's frontmatter (``flowly.skills.frontmatter``).

        Args:
            name: Skill name.

        Returns:
            Metadata dict or None. ``name`` and ``description``, where given,
            are always one line of text.
        """
        if ":" in name:
            content = self.load_skill(name)
        else:
            skill_file = self.skill_file(name, include_disabled=True)
            content = skill_file.read_text(encoding="utf-8") if skill_file else None
        if not content or not content.startswith("---"):
            return None

        from flowly.skills import frontmatter

        metadata, body = frontmatter.parse(content)
        if body is content:
            return None  # the frontmatter is never closed
        for key in ("name", "description"):
            if key in metadata:
                metadata[key] = frontmatter.text(metadata[key])
        return metadata

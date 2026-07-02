from __future__ import annotations

import html as _html
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Iterable, Set

from lxml import etree


NS = {"f": "http://xmlns.oracle.com/Forms"}


def _h(s: str) -> str:
    return _html.escape(s or "", quote=True)


def _decode_forms_text(s: str) -> str:
    if not s:
        return ""
    return _html.unescape(s).replace("\r\n", "\n").replace("\r", "\n")



_NULL_ONLY_RE = re.compile(r"(?is)^\s*(begin\s*)?null\s*;\s*(end\s*;\s*)?$")

def _is_null_only(code: str) -> bool:
    if not code:
        return True
    c = code.strip()
    if not c:
        return True
    return bool(_NULL_ONLY_RE.match(c))

_WORD_BOUNDARY = re.compile(r"(?<![A-Z0-9_])([A-Z][A-Z0-9_]{2,})(?![A-Z0-9_])")


@dataclass
class Item:
    block: str
    name: str
    prompt: str
    enabled: str
    displayed: str
    required: str
    max_length: str
    item_type: str
    datatype: str
    canvas: str

    @property
    def full_name(self) -> str:
        return f"{self.block}.{self.name}"


@dataclass
class Trigger:
    owner_type: str  # FORM/BLOCK/ITEM
    owner_name: str
    name: str
    code: str
    has_code: bool


@dataclass
class ProgramUnit:
    name: str
    kind: str
    code: str



# ---------------- STANDARDS/ObjectLibrary XML (optional) ----------------

@dataclass
class LibraryIndex:
    triggers_by_name: Dict[str, str]
    program_units_by_name: Dict[str, ProgramUnit]

def load_object_library(xml_path: Path) -> LibraryIndex:
    """Parse an Oracle Forms ObjectLibrary XML export and index triggers/program units by name (upper)."""
    triggers: Dict[str, str] = {}
    pus: Dict[str, ProgramUnit] = {}
    if not xml_path:
        return LibraryIndex(triggers, pus)
    try:
        tree = etree.parse(str(xml_path))
        root = tree.getroot()
    except Exception:
        return LibraryIndex(triggers, pus)

    for tr in root.findall('.//f:Trigger', namespaces=NS):
        name = (tr.get('Name') or '').strip()
        if not name:
            continue
        code = _decode_forms_text(tr.get('TriggerText') or '')
        if _is_null_only(code):
            continue
        triggers[name.upper()] = code

    for pu in root.findall('.//f:ProgramUnit', namespaces=NS):
        name = (pu.get('Name') or '').strip()
        if not name:
            continue
        code = _decode_forms_text(pu.get('ProgramUnitText') or '')
        if _is_null_only(code):
            continue
        kind = 'Unknown'
        m = re.search(r"(?is)^\s*(procedure|function|package(\s+body)?)\s+([a-z0-9_]+)", code)
        if m:
            if m.group(1).lower().startswith('package'):
                kind = 'Package'
            else:
                kind = m.group(1).capitalize()
        if name.upper() not in pus:
            pus[name.upper()] = ProgramUnit(name=name, kind=kind, code=code)

    return LibraryIndex(triggers, pus)

def _slug(s: str) -> str:
    s = (s or "").strip().lower()
    s = re.sub(r"[^a-z0-9]+", "-", s)
    return s.strip("-") or "x"


def datetime_now_str() -> str:
    from datetime import datetime
    return datetime.now().strftime("%Y-%m-%d %H:%M")



# ---------------- UI visibility helpers ----------------

_CANVAS_VIS_PATTERNS = [
    # (kind, regex)
    ("SHOW_VIEW", re.compile(r"(?is)\bSHOW_VIEW\s*\(\s*'([^']+)'\s*\)")),
    ("HIDE_VIEW", re.compile(r"(?is)\bHIDE_VIEW\s*\(\s*'([^']+)'\s*\)")),
    ("SET_VIEW_PROPERTY", re.compile(r"(?is)\bSET_VIEW_PROPERTY\s*\(\s*'([^']+)'\s*,\s*VISIBLE\s*,\s*(PROPERTY_TRUE|PROPERTY_FALSE)\s*\)")),
    ("SET_CANVAS_PROPERTY", re.compile(r"(?is)\bSET_CANVAS_PROPERTY\s*\(\s*'([^']+)'\s*,\s*VISIBLE\s*,\s*(PROPERTY_TRUE|PROPERTY_FALSE)\s*\)")),
]

def _extract_canvas_visibility_actions(code: str) -> List[Tuple[str,str,str]]:
    """Return list of (target, action_kind, detail) from a code text."""
    out = []
    if not code:
        return out
    for kind, rx in _CANVAS_VIS_PATTERNS:
        for m in rx.finditer(code):
            target = (m.group(1) or "").strip()
            detail = ""
            if kind in ("SET_VIEW_PROPERTY", "SET_CANVAS_PROPERTY") and m.lastindex and m.lastindex >= 2:
                detail = (m.group(2) or "").strip().upper()
            if target:
                out.append((target, kind, detail))
    return out

# ---------------- PL/SQL helpers ----------------

def _strip_comments_and_strings_scan(plsql: str):
    """
    Generator yielding (i, ch) for characters that are outside strings/comments.
    Used by token scanners.
    """
    i = 0
    n = len(plsql)
    in_str = False
    in_line = False
    in_block = False

    while i < n:
        ch = plsql[i]
        nxt = plsql[i + 1] if i + 1 < n else ""

        if not in_str and not in_block and ch == "-" and nxt == "-":
            in_line = True
            i += 2
            continue
        if in_line:
            if ch == "\n":
                in_line = False
            i += 1
            continue

        if not in_str and not in_line and not in_block and ch == "/" and nxt == "*":
            in_block = True
            i += 2
            continue
        if in_block:
            if ch == "*" and nxt == "/":
                in_block = False
                i += 2
            else:
                i += 1
            continue

        if ch == "'" and not in_line and not in_block:
            if in_str and nxt == "'":  # escaped ''
                i += 2
                continue
            in_str = not in_str
            i += 1
            continue

        if in_str:
            i += 1
            continue

        yield i, ch
        i += 1


def extract_subroutine_block(plsql: str, routine_name: str) -> str:
    """
    Extract procedure/function <routine_name> block even if it ends with plain END;.
    Works within package bodies too.
    """
    if not plsql or not routine_name:
        return ""
    rn = routine_name
    # find declaration start
    m = re.search(rf"(?is)\b(procedure|function)\s+{re.escape(rn)}\b", plsql)
    if not m:
        return ""
    start = m.start()

    # scan for outer BEGIN/END depth
    depth = 0
    began = False
    i = start
    n = len(plsql)

    def is_word_at(pos: int, word: str) -> bool:
        L = len(word)
        if pos < 0 or pos + L > n:
            return False
        seg = plsql[pos:pos + L]
        if seg.lower() != word.lower():
            return False
        # word boundary
        before = plsql[pos - 1] if pos > 0 else " "
        after = plsql[pos + L] if pos + L < n else " "
        if (before.isalnum() or before == "_") or (after.isalnum() or after == "_"):
            return False
        return True

    # Use filtered scan outside strings/comments
    for j, _ in _strip_comments_and_strings_scan(plsql[start:]):
        pos = start + j
        if is_word_at(pos, "begin"):
            began = True
            depth += 1
            continue
        if is_word_at(pos, "end"):
            # ignore END IF / END LOOP / END CASE
            rest = plsql[pos:pos + 20].lower()
            if re.match(r"end\s+(if|loop|case)\b", rest):
                continue
            if began:
                depth = max(0, depth - 1)
                if depth == 0:
                    semi = plsql.find(";", pos)
                    end_pos = semi + 1 if semi != -1 else pos + 3
                    return plsql[start:end_pos].strip() + "\n"

    # fallback: cut until next procedure/function declaration
    nxt = re.search(r"(?is)\b(procedure|function)\s+[a-z0-9_]+\b", plsql[m.end():])
    if nxt:
        return plsql[start:m.end() + nxt.start()].strip() + "\n"
    return plsql[start:].strip() + "\n"


# ---------------- Parser ----------------

class FormsParser:
    def __init__(self, xml_path: Path):
        self.xml_path = Path(xml_path)
        self.tree = etree.parse(str(self.xml_path))
        self.root = self.tree.getroot()
        self.form = self.root.find("f:FormModule", namespaces=NS)
        if self.form is None:
            raise ValueError("Invalid Forms XML: missing <FormModule>")

        self.module_name = self.form.get("Name") or "MODULE"
        self.module_title = self.form.get("Title") or ""

        # Optional external program units (e.g., from STANDARDS ObjectLibrary XML)
        self.external_program_units: Dict[str, ProgramUnit] = {}


    def iter_blocks(self) -> Iterable[etree._Element]:
        yield from self.form.findall(".//f:Block", namespaces=NS)

    def iter_triggers(self) -> Iterable[etree._Element]:
        yield from self.form.findall(".//f:Trigger", namespaces=NS)

    def iter_program_units(self) -> Iterable[etree._Element]:
        yield from self.form.findall(".//f:ProgramUnit", namespaces=NS)


    def extract_canvases(self) -> Set[str]:
        canv = set()
        for c in self.form.findall(".//f:Canvas", namespaces=NS):
            name = (c.get("Name") or "").strip()
            if name:
                canv.add(name.upper())
        # Some forms use Views without explicit Canvas nodes; keep canvases-only here.
        return canv

    def block_is_on_canvas(self, block_el: etree._Element) -> bool:
        for it in block_el.findall(".//f:Item", namespaces=NS):
            canvas = (it.get("CanvasName") or "").strip()
            if canvas:
                return True
        return False

    def item_is_on_canvas(self, item_el: etree._Element) -> bool:
        return bool((item_el.get("CanvasName") or "").strip())

    def extract_items_for_block(self, block_el: etree._Element) -> List[Item]:
        bname = block_el.get("Name") or ""
        out: List[Item] = []
        for it in block_el.findall(".//f:Item", namespaces=NS):
            if not self.item_is_on_canvas(it):
                continue

            name = it.get("Name") or ""
            prompt = it.get("Prompt") or it.get("Label") or ""
            max_len = it.get("MaximumLength") or ""
            item_type = it.get("ItemType") or ""
            datatype = it.get("DataType") or ""
            canvas = it.get("CanvasName") or ""

            if not item_type:
                if canvas:
                    item_type = "Text Item"

            enabled = "No" if (it.get("Enabled") == "false" or it.get("KeyboardNavigable") == "false") else "Yes"
            displayed = "No" if (it.get("Visible") == "false") else "Yes"
            required = "Yes" if (it.get("Required") == "true") else "No"

            out.append(Item(
                block=bname, name=name, prompt=prompt,
                enabled=enabled, displayed=displayed, required=required,
                max_length=max_len, item_type=item_type, datatype=datatype, canvas=canvas
            ))
        return out

    def extract_triggers(self) -> List[Trigger]:
        out: List[Trigger] = []
        for tr in self.iter_triggers():
            tname = tr.get("Name") or ""
            code = _decode_forms_text(tr.get("TriggerText") or "")
            has_code = bool(code.strip())

            owner_type = "FORM"
            owner_name = self.module_name

            parent = tr.getparent()
            while parent is not None:
                tag = etree.QName(parent).localname
                if tag == "Item":
                    b = parent.getparent()
                    while b is not None and etree.QName(b).localname != "Block":
                        b = b.getparent()
                    block_name = (b.get("Name") if b is not None else "")
                    owner_type = "ITEM"
                    owner_name = f"{block_name}.{parent.get('Name')}"
                    break
                if tag == "Block":
                    owner_type = "BLOCK"
                    owner_name = parent.get("Name") or owner_name
                    break
                parent = parent.getparent()

            out.append(Trigger(owner_type=owner_type, owner_name=owner_name, name=tname, code=code, has_code=has_code))
        return out

    def extract_canvas_meta(self) -> Dict[str, Dict[str, str]]:
        """
        Canvas metadata: frame title (from Graphics.FrameTitle) and WindowName.
        Keys are upper-case canvas names.
        """
        canvases: Dict[str, Dict[str, str]] = {}
        for c in self.form.findall(".//f:Canvas", namespaces=NS):
            name = (c.get("Name") or "").strip()
            if not name:
                continue
            window = (c.get("WindowName") or "").strip()
            frame_title = ""
            g = c.find("f:Graphics", namespaces=NS)
            if g is not None:
                frame_title = (g.get("FrameTitle") or "").strip()
            canvases[name.upper()] = {"name": name, "frame_title": frame_title, "window": window}
        return canvases

    def extract_items_by_canvas(self) -> Dict[str, List[str]]:
        """
        Map canvas name -> list of BLOCK.ITEM placed on that canvas (CanvasName attribute).
        """
        out: Dict[str, List[str]] = {}
        for b in self.form.findall(".//f:Block", namespaces=NS):
            bname = (b.get("Name") or "").strip()
            if not bname:
                continue
            for it in b.findall(".//f:Item", namespaces=NS):
                iname = (it.get("Name") or "").strip()
                if not iname:
                    continue
                canvas = (it.get("CanvasName") or "").strip()
                if canvas:
                    out.setdefault(canvas.upper(), []).append(f"{bname}.{iname}")
        return out


    def extract_item_canvas_map(self) -> Dict[str, str]:
        """
        Map 'BLOCK.ITEM' -> CANVASNAME (upper). Best-effort.
        """
        m: Dict[str, str] = {}
        for b in self.form.findall(".//f:Block", namespaces=NS):
            bname = (b.get("Name") or "").strip()
            if not bname:
                continue
            for it in b.findall(".//f:Item", namespaces=NS):
                iname = (it.get("Name") or "").strip()
                if not iname:
                    continue
                canvas = (it.get("CanvasName") or "").strip()
                if canvas:
                    m[f"{bname}.{iname}".upper()] = canvas.upper()
        return m


    def extract_program_units(self) -> Dict[str, ProgramUnit]:
        out: Dict[str, ProgramUnit] = {}
        for pu in self.iter_program_units():
            name = pu.get("Name") or ""
            code = _decode_forms_text(pu.get("ProgramUnitText") or "")
            if not name or not code.strip():
                continue
            kind = "Unknown"
            m = re.search(r"(?is)^\s*(procedure|function|package(\s+body)?)\s+([a-z0-9_]+)", code)
            if m:
                if m.group(1).lower().startswith("package"):
                    kind = "Package"
                else:
                    kind = m.group(1).capitalize()
            out[name.upper()] = ProgramUnit(name=name, kind=kind, code=code)
        # merge optional external program units (do not override local)
        if getattr(self, 'external_program_units', None):
            for k, pu in self.external_program_units.items():
                if k not in out and pu and not _is_null_only(pu.code):
                    out[k] = pu
        return out

    def find_code_for_routine(self, routine_name: str) -> str:
        """
        Find routine code by:
        1) exact ProgramUnit name
        2) searching inside all ProgramUnitText for a procedure/function with that name
        """
        pus = self.extract_program_units()
        direct = pus.get(routine_name.upper())
        if direct:
            return direct.code

        # search embedded
        needle = re.compile(rf"(?is)\b(procedure|function)\s+{re.escape(routine_name)}\b")
        for pu in pus.values():
            if needle.search(pu.code):
                blk = extract_subroutine_block(pu.code, routine_name)
                return blk or pu.code
        return ""

    # LOV via key_lists
    def extract_key_lists_branches(self) -> Dict[str, str]:
        code = self.find_code_for_routine("key_lists")
        if not code:
            return {}

        tokens = self._scan_if_tokens(code)

        # include item_name too
        cond_pat = re.compile(r"(cur_item|item|item_name|:system\.cursor_item)\s*=\s*'([^']+)'", re.IGNORECASE)

        branches: Dict[str, str] = {}
        for t in tokens:
            if t["type"] not in ("IF", "ELSIF"):
                continue
            start = t["start"]
            then_idx = code.lower().find("then", start)
            if then_idx == -1:
                continue
            header = code[start:then_idx + 4]
            m = cond_pat.search(header)
            if not m:
                continue
            target = m.group(2).strip().upper()
            snippet = self._capture_if_ladder_snippet(code, tokens, t)
            if snippet and snippet.strip():
                branches[target] = snippet.strip() + "\n"
        return branches

    # Validations via MAIN_VALIDATION.main_logic
    def extract_validation_map(self) -> Dict[str, str]:
        code = self.find_code_for_routine("MAIN_VALIDATION")
        if not code:
            return {}
        tokens = self._scan_if_tokens(code)
        cond_pat = re.compile(r"(cur_item|item|item_name|:system\.cursor_item)\s*=\s*'([^']+)'", re.IGNORECASE)
        chk_pat = re.compile(r"\b(CHK_[A-Z0-9_]+)\b", re.IGNORECASE)

        mapping: Dict[str, str] = {}
        for t in tokens:
            if t["type"] not in ("IF", "ELSIF"):
                continue
            start = t["start"]
            then_idx = code.lower().find("then", start)
            if then_idx == -1:
                continue
            header = code[start:then_idx + 4]
            m = cond_pat.search(header)
            if not m:
                continue
            field = m.group(2).strip().upper()
            snippet = self._capture_if_ladder_snippet(code, tokens, t)
            mchk = chk_pat.search(snippet)
            if mchk:
                mapping[field] = mchk.group(1).upper()
        return mapping

    # IF/ELSIF/ELSE/END IF token scan (outside strings/comments)
    def _scan_if_tokens(self, code: str) -> List[dict]:
        tokens = []
        i = 0
        n = len(code)
        in_str = False
        in_line = False
        in_block = False

        def is_word_char(c: str) -> bool:
            return c.isalnum() or c == "_"

        while i < n:
            ch = code[i]
            nxt = code[i + 1] if i + 1 < n else ""

            if not in_str and not in_block and ch == "-" and nxt == "-":
                in_line = True
                i += 2
                continue
            if in_line:
                if ch == "\n":
                    in_line = False
                i += 1
                continue
            if not in_str and not in_line and not in_block and ch == "/" and nxt == "*":
                in_block = True
                i += 2
                continue
            if in_block:
                if ch == "*" and nxt == "/":
                    in_block = False
                    i += 2
                else:
                    i += 1
                continue

            if ch == "'" and not in_line and not in_block:
                if in_str and nxt == "'":
                    i += 2
                    continue
                in_str = not in_str
                i += 1
                continue
            if in_str:
                i += 1
                continue

            if code[i:i + 6].lower() == "end if" and (i == 0 or not is_word_char(code[i - 1])) and (i + 6 == n or not is_word_char(code[i + 6])):
                tokens.append({"type": "END_IF", "start": i})
                i += 6
                continue

            for kw, typ in (("elsif", "ELSIF"), ("else", "ELSE"), ("if", "IF")):
                L = len(kw)
                if code[i:i + L].lower() == kw and (i == 0 or not is_word_char(code[i - 1])) and (i + L == n or not is_word_char(code[i + L])):
                    tokens.append({"type": typ, "start": i})
                    i += L
                    break
            else:
                i += 1

        for idx, t in enumerate(tokens):
            t["idx"] = idx
        return tokens

    def _capture_if_ladder_snippet(self, code: str, tokens: List[dict], branch_token: dict) -> str:
        depth = 0
        branch_idx = branch_token["idx"]
        for t in tokens[:branch_idx]:
            if t["type"] == "IF":
                depth += 1
            elif t["type"] == "END_IF":
                depth = max(0, depth - 1)

        start_depth = depth
        ladder_depth = start_depth + (1 if branch_token["type"] == "IF" else 0)

        start_pos = branch_token["start"]
        end_pos = None

        depth = start_depth
        for t in tokens[branch_idx:]:
            if t["type"] == "IF":
                depth += 1
            elif t["type"] == "END_IF":
                depth = max(0, depth - 1)
                if depth < ladder_depth:
                    end_kw = t["start"] + 6
                    semi = code.find(";", end_kw)
                    end_pos = semi + 1 if semi != -1 else end_kw
                    break

        if end_pos is None:
            return code[start_pos:].strip()
        return code[start_pos:end_pos].strip()


# --------------- HTML builder ---------------




def _enclosing_subprogram_name(code: str, line_idx: int) -> str:
    """
    Return the most specific subprogram name (FUNCTION/PROCEDURE) that encloses the given line index.
    Strategy:
      - Look at all FUNCTION/PROCEDURE headers up to line_idx.
      - Return the last one encountered (closest above), ignoring package headers.
    """
    if not code or line_idx is None:
        return ""
    lines = code.splitlines()
    upto = "\n".join(lines[:line_idx+1])

    # Match headers like: PROCEDURE NAME ... IS / AS
    headers = list(re.finditer(r"(?im)^\s*(FUNCTION|PROCEDURE)\s+([A-Z0-9_]+)\b", upto))
    if not headers:
        return ""
    return headers[-1].group(2).upper()

def extract_if_context_snippet(code: str, statement: str, max_lines: int = 80) -> str:
    """
    Best-effort: returns a snippet consisting of the nearest IF/ELSIF line above the statement
    plus lines until the matching END IF (or max_lines).
    Falls back to a small window around the statement.
    """
    if not code or not statement:
        return ""
    lines = code.splitlines()
    # find statement line index (first occurrence)
    idx = None
    for i, ln in enumerate(lines):
        if statement.strip() and statement.strip().lower() in ln.lower():
            idx = i
            break
    if idx is None:
        return "\n".join(lines[:min(len(lines), 8)])
    # search upwards for IF/ELSIF/CASE line
    start = idx
    for j in range(idx, max(-1, idx-60), -1):
        t = lines[j].strip().lower()
        if t.startswith("if ") or t.startswith("elsif ") or t.startswith("case ") or t.startswith("when "):
            start = j
            break
    # now try to include until end if (match nesting roughly)
    end = min(len(lines)-1, idx+1)
    depth = 0
    for k in range(start, min(len(lines), start+max_lines)):
        t = lines[k].strip().lower()
        if re.match(r"^\s*if\b", lines[k], flags=re.I):
            depth += 1
        if re.match(r"^\s*end\s+if\b", lines[k], flags=re.I):
            depth = max(0, depth-1)
            end = k
            if depth == 0 and k >= idx:
                break
        # stop at next procedure/function/end if it runs too far
        if k > idx and depth == 0 and re.match(r"^\s*(procedure|function)\b", lines[k], flags=re.I):
            end = k-1
            break
    snippet = "\n".join(lines[start:end+1]).strip()
    if not snippet:
        lo = max(0, idx-5); hi = min(len(lines), idx+6)
        snippet = "\n".join(lines[lo:hi]).strip()
    return snippet


def _strip_comments_only_preserve_strings(code: str) -> str:
    """Remove /* */ and -- comments but keep string literals intact. Preserve line breaks."""
    if not code:
        return ""
    def _block_repl(m):
        s = m.group(0)
        return "\n" * s.count("\n")
    code = re.sub(r"(?s)/\*.*?\*/", _block_repl, code)
    code = re.sub(r"(?m)--.*?$", "", code)
    return code

def _strip_comments_preserve_newlines(code: str) -> str:
    """
    Remove /* */ and -- comments and string literals, but preserve line breaks
    so line-based context extraction does not drift.
    """
    if not code:
        return ""
    # strings -> ''
    code = re.sub(r"(?s)'(?:''|[^'])*'", "''", code)
    # block comments -> keep same number of newlines
    def _block_repl(m):
        s = m.group(0)
        return "\n" * s.count("\n")
    code = re.sub(r"(?s)/\*.*?\*/", _block_repl, code)
    # single-line comments -> strip content but keep newline
    code = re.sub(r"(?m)--.*?$", "", code)
    return code

def _dedupe_logic_entries(entries):
    """
    Deduplicate by (prop, val, src, subprogram, stmt, snippet).
    Keep first occurrence.
    """
    seen=set()
    out=[]
    for e in entries or []:
        key=(e.get("prop"), e.get("val"), e.get("src"), e.get("subprogram"), e.get("stmt"), e.get("snippet"))
        if key in seen:
            continue
        seen.add(key)
        out.append(e)
    return out

def extract_ui_state_rules(code_map: Dict[str, str]) -> Dict[str, List[Dict[str, str]]]:
    """
    Best-effort extraction of UI state statements from used code.
    IMPORTANT: we store exact line index to reliably attribute to subprogram.
    Returns dict with keys: "items", "canvases"
    Each rule:
      target, property, value, stmt, expr, source, line_idx
    """
    ui_rules = {"items": [], "canvases": []}

    # Patterns (match in comment-stripped code)
    pat_set_item = re.compile(r"(?is)\bSET_ITEM_PROPERTY\s*\(\s*'([^']+)'\s*,\s*([A-Z0-9_]+)\s*,\s*([A-Z0-9_]+)\s*\)\s*;")
    pat_set_view = re.compile(r"(?is)\bSET_VIEW_PROPERTY\s*\(\s*'([^']+)'\s*,\s*([A-Z0-9_]+)\s*,\s*([A-Z0-9_]+)\s*\)\s*;")
    pat_show_view = re.compile(r"(?is)\bSHOW_VIEW\s*\(\s*'([^']+)'\s*\)\s*;")
    pat_hide_view = re.compile(r"(?is)\bHIDE_VIEW\s*\(\s*'([^']+)'\s*\)\s*;")
    pat_set_canvas = re.compile(r"(?is)\bSET_CANVAS_PROPERTY\s*\(\s*'([^']+)'\s*,\s*([A-Z0-9_]+)\s*,\s*([A-Z0-9_]+)\s*\)\s*;")

    def _add(rule_list: List[Dict[str, str]], *, target: str, prop: str, val: str, stmt: str, source: str, line_idx: int):
        rule_list.append({
            "target": target,
            "property": prop,
            "value": val,
            "stmt": stmt,
            "expr": stmt,
            "source": source,
            "line_idx": line_idx,
        })

    for source_id, code in code_map.items():
        if not code:
            continue
        cc = _strip_comments_only_preserve_strings(code)

        # Item properties
        for m in pat_set_item.finditer(cc):
            line_idx = cc[:m.start()].count("\n")
            stmt = m.group(0).strip()
            _add(ui_rules["items"], target=m.group(1).upper(), prop=m.group(2).upper(), val=m.group(3).upper(),
                 stmt=stmt, source=source_id, line_idx=line_idx)

        # Canvas/View properties
        for m in pat_set_view.finditer(cc):
            line_idx = cc[:m.start()].count("\n")
            stmt = m.group(0).strip()
            _add(ui_rules["canvases"], target=m.group(1).upper(), prop=m.group(2).upper(), val=m.group(3).upper(),
                 stmt=stmt, source=source_id, line_idx=line_idx)

        for m in pat_set_canvas.finditer(cc):
            line_idx = cc[:m.start()].count("\n")
            stmt = m.group(0).strip()
            _add(ui_rules["canvases"], target=m.group(1).upper(), prop=m.group(2).upper(), val=m.group(3).upper(),
                 stmt=stmt, source=source_id, line_idx=line_idx)

        for m in pat_show_view.finditer(cc):
            line_idx = cc[:m.start()].count("\n")
            stmt = m.group(0).strip()
            _add(ui_rules["canvases"], target=m.group(1).upper(), prop="VISIBLE", val="PROPERTY_TRUE",
                 stmt=stmt, source=source_id, line_idx=line_idx)

        for m in pat_hide_view.finditer(cc):
            line_idx = cc[:m.start()].count("\n")
            stmt = m.group(0).strip()
            _add(ui_rules["canvases"], target=m.group(1).upper(), prop="VISIBLE", val="PROPERTY_FALSE",
                 stmt=stmt, source=source_id, line_idx=line_idx)

    return ui_rules

class HtmlReportBuilder:
    def __init__(self, template_html: str):
        self.template = template_html

    def build(self, module_name: str, module_title: str, nav_html: str, content_html: str) -> str:
        out = self.template
        out = out.replace("__MODULE_NAME__", module_name)
        out = out.replace("__MODULE_TITLE__", module_title)
        out = out.replace("__NAV_HTML__", nav_html)
        out = out.replace("__CONTENT_HTML__", content_html)
        return out

def render_trigger_details(t: Trigger, uid: str = "") -> str:
    title = t.name if t.owner_type == "FORM" else f"{t.owner_name} — {t.name}"
    if t.has_code:
        return f"""
    <details{(' id="' + uid + '"') if uid else ''}>
      <summary>{_h(title)}</summary>
      <div class="codewrap">
        <button class="copy" data-copy="code">Copy</button>
        <pre><code>{_h(t.code)}</code></pre>
      </div>
    </details>
"""
    return ""  # don't render empty triggers


def generate_report(xml_path: Path, output_html_path: Path, template_path: Path, standards_xml_path: Optional[Path] = None, progress=None) -> None:
    def log(msg: str):
        if progress:
            progress(msg)

    log("Parsing XML…")
    parser = FormsParser(xml_path)
    lib_index = load_object_library(standards_xml_path) if standards_xml_path else LibraryIndex({}, {})
    program_units = parser.extract_program_units()
    parser.external_program_units = lib_index.program_units_by_name if standards_xml_path else {}

    # Merge in Program Units from optional STANDARDS ObjectLibrary XML (used for subclassed/standard code).
    if lib_index.program_units_by_name:
        for k, pu in lib_index.program_units_by_name.items():
            if k not in program_units and not _is_null_only(pu.code):
                program_units[k] = pu
        log(f"Loaded {len(lib_index.program_units_by_name)} program units from STANDARDS XML (non-null).")

    log("Extracting blocks/items…")
    blocks = [b for b in parser.iter_blocks() if parser.block_is_on_canvas(b)]
    block_names = [b.get("Name") for b in blocks if b.get("Name")]

    items_by_block: Dict[str, List[Item]] = {}
    for b in blocks:
        bname = b.get("Name") or ""
        items_by_block[bname] = parser.extract_items_for_block(b)

    log("Extracting triggers…")
    triggers = parser.extract_triggers()

    # Resolve subclassed/global trigger code from optional ObjectLibrary (STANDARDS) XML export.
    if lib_index.triggers_by_name:
        resolved = 0
        new_triggers = []
        for t in triggers:
            code = t.code or ""
            if _is_null_only(code):
                lib_code = lib_index.triggers_by_name.get((t.name or "").upper())
                if lib_code and not _is_null_only(lib_code):
                    t = Trigger(owner_type=t.owner_type, owner_name=t.owner_name, name=t.name, code=lib_code, has_code=True)
                    resolved += 1
                else:
                    t = Trigger(owner_type=t.owner_type, owner_name=t.owner_name, name=t.name, code="", has_code=False)
            new_triggers.append(t)
        triggers = new_triggers
        if resolved:
            log(f"Resolved {resolved} subclassed triggers from STANDARDS XML.")
    global_triggers = [t for t in triggers if t.owner_type == "FORM" and t.has_code]
    item_triggers = [t for t in triggers if t.owner_type == "ITEM" and t.has_code]

    log("Resolving LOV branches via key_lists…")
    lov_branches = parser.extract_key_lists_branches()

    log("Resolving Validations via MAIN_VALIDATION…")
    validation_map = parser.extract_validation_map()

    # CHK code can be embedded in packages; extract on demand
    def find_chk_code(chk: str) -> str:
        # exact program unit
        pu = program_units.get(chk.upper())
        if pu and pu.code.strip():
            return pu.code
        # embedded
        for p in program_units.values():
            blk = extract_subroutine_block(p.code, chk)
            if blk.strip():
                return blk
        return ""

    used_chk: Set[str] = set(validation_map.values())

    # Reachability closure for program units (used by code)
    log("Computing used Program Units…")
    used_code_texts: List[str] = []
    for t in triggers:
        if t.has_code:
            used_code_texts.append(t.code)
    used_code_texts.extend(lov_branches.values())

    # include MAIN_VALIDATION and key_lists routine text if found
    mv = parser.find_code_for_routine("MAIN_VALIDATION")
    kl = parser.find_code_for_routine("key_lists")
    if mv.strip():
        used_code_texts.append(mv)
    if kl.strip():
        used_code_texts.append(kl)

    for chk in list(used_chk):
        cc = find_chk_code(chk)
        if cc.strip():
            used_code_texts.append(cc)

    def find_refs(text: str) -> Set[str]:
        refs = set()
        up = text.upper()
        for m in _WORD_BOUNDARY.finditer(up):
            name = m.group(1)
            if name in program_units:
                refs.add(name)
        return refs

    used_units: Set[str] = set()
    frontier = set()
    for txt in used_code_texts:
        frontier |= find_refs(txt)

    # also include container packages if they hold key routines
    for pkg in ("USER_TRIGGERS", "MAIN_VALIDATION", "USER_LOV"):
        if pkg in program_units and any(pkg.lower() in (mv+kl).lower() for _ in [0]):
            frontier.add(pkg)

    while frontier:
        name = frontier.pop()
        if name in used_units or name not in program_units:
            continue
        used_units.add(name)
        frontier |= find_refs(program_units[name].code) - used_units

    used_program_units = [program_units[n] for n in sorted(used_units)]

    # -------- Build content --------
    log("Building HTML…")
    now = datetime_now_str()
    blocks_on_canvas = len([bn for bn in block_names if items_by_block.get(bn)])
    items_on_canvas = sum(len(v) for v in items_by_block.values())
    lov_found = len(lov_branches)
    used_chk_count = len([c for c in used_chk if find_chk_code(c).strip()])
    global_trigger_count = len(global_triggers)
    used_pu_count = len(used_program_units)

    overview_html = f"""
<section id="overview" class="section">
  <details open>
    <summary>Overview</summary>
    <div class="kv">
      <div class="small">Module</div><div>{_h(parser.module_name)}</div>
      <div class="small">Title</div><div>{_h(parser.module_title)}</div>
    </div>
    <div class="card">
      <details open>
        <summary>Overview</summary>
        <div class="kv">
          <div class="small">Module</div><div>{_h(parser.module_name)}</div>
          <div class="small">Title</div><div>{_h(parser.module_title)}</div>
          <div class="small">Blocks (on-canvas)</div><div>{blocks_on_canvas}</div>
          <div class="small">Items (on-canvas)</div><div>{items_on_canvas}</div>
          <div class="small">LOV branches found</div><div>{lov_found}</div>
          <div class="small">Used CHK_* validations</div><div>{used_chk_count}</div>
          <div class="small">Global triggers (included)</div><div>{global_trigger_count}</div>
          <div class="small">Used Program Units</div><div>{used_pu_count}</div>
          <div class="small">Generated</div><div>{_h(now)}</div>
        </div>
      </details>
    </div>
  </details>
</section>
""".strip()

    # Program units
    pu_parts = ["""
<section id="program-units" class="section">
  <details open>
    <summary>Program Units</summary>
    <div class="small">Only program units referenced by reachable code are shown.</div>
    <div class="pu-list">
"""]
    for pu in used_program_units:
        pu_parts.append(f"""
      <details id="pu-{_slug(pu.name)}">
        <summary>{_h(pu.name)} <span class="pill">({pu.kind})</span></summary>
        <details class="mini">
          <summary><span class="pill">Code</span></summary>
          <div class="codewrap">
            <button class="copy" data-copy="code">Copy</button>
            <pre><code>{_h(pu.code)}</code></pre>
          </div>
        </details>
      </details>
""")
    pu_parts.append("""
    </div>
  </details>
</section>
""")
    program_units_html = "".join(pu_parts)

    # Global triggers
    global_triggers_html = ""
    if global_triggers:
        gt_parts = ["""
<section id="global-triggers" class="section">
  <details open>
    <summary>Global Triggers</summary>
"""]
        for t in sorted(global_triggers, key=lambda x: x.name):
            gt_parts.append(render_trigger_details(t, uid=f"trig-{_slug(t.owner_name or 'form')}-{_slug(t.name)}"))
        gt_parts.append("""
  </details>
</section>
""")
        global_triggers_html = "".join(gt_parts)

    # Conditional canvases (shown/hidden by code)
    log("Resolving conditional canvases…")
    canvas_meta = parser.extract_canvas_meta() if hasattr(parser, 'extract_canvas_meta') else {}
    canvas_names = parser.extract_canvases() if hasattr(parser, 'extract_canvases') else set(canvas_meta.keys())
    items_by_canvas = parser.extract_items_by_canvas() if hasattr(parser, 'extract_items_by_canvas') else {}
    item_canvas_map = parser.extract_item_canvas_map() if hasattr(parser, 'extract_item_canvas_map') else {}
    canvas_actions: Dict[str, List[Tuple[str, str, str, str]]] = {}  # canvas -> (action, detail, source_label, source_anchor)

    # helper to add actions
    def _add_actions(code: str, source_label: str, source_anchor: str):
        for target, kind, detail in _extract_canvas_visibility_actions(code):
            key = target.upper()
            # Only report if it looks like a known canvas OR it's referenced in a visibility function (best-effort)
            if canvas_names and key not in canvas_names:
                # still allow, because some use VIEW names; keep it but mark as VIEW.
                pass
            canvas_actions.setdefault(key, []).append((kind, detail, source_label, source_anchor))

    # scan triggers with code
    for t in triggers:
        if not t.has_code:
            continue
        anchor = ""
        if t.owner_type == "FORM":
            anchor = f"trig-{_slug(t.owner_name or 'form')}-{_slug(t.name)}"
        elif t.owner_type == "BLOCK":
            anchor = f"trig-{_slug(t.owner_name)}-{_slug(t.name)}"
        else:
            anchor = f"trig-{_slug(t.owner_name)}-{_slug(t.name)}"
        _add_actions(t.code, f"{t.owner_type}: {t.owner_name} — {t.name}", f"#{anchor}")

    # scan used program units (by name reference)
    for pu in used_program_units:
        _add_actions(pu.code, f"PU: {pu.name}", f"#pu-{_slug(pu.name)}")

    source_code_map: Dict[str, str] = {}

    # Global Triggers (rendered with stable ids)
    for t in global_triggers:
        if not t.code.strip():
            continue
        anchor = f"trig-{_slug(t.owner_name)}-{_slug(t.name)}"
        source_code_map[anchor] = t.code

    for pu in used_program_units:
        if not pu.code.strip():
            continue
        anchor = f"pu-{_slug(pu.name)}"
        source_code_map[anchor] = pu.code

    ui_rules = extract_ui_state_rules(source_code_map)

    


    # Augment canvas UI logic using SHOW_CASE routing (best-effort).
    # We capture the exact IF/ELSIF clause that maps v_case to canvas/view names.
    def _augment_canvas_ui_rules_with_show_case():
        known_canv = set([c.upper() for c in canvas_names]) if canvas_names else set()
        if not known_canv:
            return
        case_pat = re.compile(r"(?i)^\s*(IF|ELSIF)\s+v_case\s*=\s*'([^']+)'\s*THEN\b")
        stop_pat = re.compile(r"(?i)^\s*(ELSIF|ELSE|END\s+IF)\b")
        lit_pat = re.compile(r"'([^']+)'")

        for src_id, code in source_code_map.items():
            if not code:
                continue
            cc = _strip_comments_only_preserve_strings(code)
            if not re.search(r"(?is)\bPROCEDURE\s+SHOW_CASE\b", cc) and not re.search(r"(?is)\bFUNCTION\s+SHOW_CASE\b", cc):
                continue
            lines = cc.splitlines()
            for i, ln in enumerate(lines):
                m = case_pat.search(ln)
                if not m:
                    continue
                case_val = m.group(2)
                j = i + 1
                body = []
                while j < len(lines):
                    if stop_pat.search(lines[j]):
                        break
                    body.append(lines[j])
                    j += 1
                clause_lines = [ln] + body
                clause_text = "\n".join([x.rstrip() for x in clause_lines]).strip()

                canv_hits = set()
                for x in clause_lines:
                    for mm in lit_pat.finditer(x):
                        lit = (mm.group(1) or "").upper()
                        if lit in known_canv:
                            canv_hits.add(lit)

                if not canv_hits:
                    continue

                for canv in sorted(canv_hits):
                    ui_rules["canvases"].append({
                        "target": canv,
                        "property": "CASE",
                        "value": f"v_case = '{case_val}'",
                        "stmt": ln.strip(),
                        "expr": ln.strip(),
                        "source": src_id,
                        "line_idx": i,
                        "snippet_override": clause_text,
                        "subprogram_hint": "SHOW_CASE",
                    })

    try:
        _augment_canvas_ui_rules_with_show_case()
    except Exception:
        pass

# -------------------------
    # UI logic extraction + call-chain (best-effort)
    # We only consider routines that actually contain UI-affecting statements (ui_rules).
    # -------------------------

    # Program unit anchors <-> names
    pu_anchor_by_name: Dict[str, str] = {}
    pu_name_by_anchor: Dict[str, str] = {}
    for pu in used_program_units:
        a = f"pu-{_slug(pu.name)}"
        pu_anchor_by_name[pu.name.upper()] = a
        pu_name_by_anchor[a] = pu.name

    # Trigger anchors <-> labels
    trig_label: Dict[str, str] = {}
    for t in global_triggers:
        a = f"trig-{_slug(t.owner_name)}-{_slug(t.name)}"
        trig_label[a] = f"{t.owner_name}.{t.name}"

    def _label_for_anchor(a: str) -> str:
        if a in pu_name_by_anchor:
            return "PU: " + pu_name_by_anchor[a]
        if a in trig_label:
            return "TRG: " + trig_label[a]
        return a

    # Build call graph among program units and triggers using CALL detection
    # NOTE: We intentionally ignore comment/string mentions.
    routine_names = [pu.name for pu in used_program_units if pu.name]
    routine_names_upper = [n.upper() for n in routine_names]

    def _strip_plsql_comments_and_strings(code: str) -> str:
        code = re.sub(r"(?is)/\*.*?\*/", " ", code or "")
        code = re.sub(r"(?m)--.*?$", " ", code)
        code = re.sub(r"(?s)'(?:''|[^'])*'", "''", code)
        return code

    def _calls_routine(code: str, routine: str) -> bool:
        s = _strip_plsql_comments_and_strings(code or "")
        # pkg.proc() and proc() and proc;
        return re.search(rf"(?i)(?<![A-Z0-9_]){re.escape(routine)}(?![A-Z0-9_])\s*(\(|;)", s) is not None

    # caller_pu -> set(callee_pu)
    pu_calls: Dict[str, set] = {n.upper(): set() for n in routine_names}
    # trigger_anchor -> set(callee_pu)
    trig_calls: Dict[str, set] = {}

    # program units: who they call
    for pu in used_program_units:
        if not pu.code.strip():
            continue
        caller = pu.name.upper()
        for rn in routine_names:
            if rn.upper() == caller:
                continue
            if _calls_routine(pu.code, rn):
                pu_calls[caller].add(rn.upper())

    # triggers: what they call
    for t in global_triggers:
        if not t.code.strip():
            continue
        a = f"trig-{_slug(t.owner_name)}-{_slug(t.name)}"
        trig_calls.setdefault(a, set())
        for rn in routine_names:
            if _calls_routine(t.code, rn):
                trig_calls[a].add(rn.upper())

    # Reverse edges: callee_pu -> list(callers) (program units + triggers)
    pu_called_by_pu: Dict[str, set] = {n.upper(): set() for n in routine_names}
    pu_called_by_trig: Dict[str, set] = {n.upper(): set() for n in routine_names}
    for caller, callees in pu_calls.items():
        for callee in callees:
            pu_called_by_pu.setdefault(callee, set()).add(caller)
    for ta, callees in trig_calls.items():
        for callee in callees:
            pu_called_by_trig.setdefault(callee, set()).add(ta)

    def extract_if_context_snippet(code: str, statement: str, max_lines: int = 90) -> str:
        if not code or not statement:
            return ""
        code = _strip_comments_only_preserve_strings(code)
        if not code or not statement:
            return ""
        lines = code.splitlines()
        idx = None
        st = statement.strip()
        for i, ln in enumerate(lines):
            if st and st.lower() in ln.lower():
                idx = i
                break
        if idx is None:
            return ""
        # find nearest IF/ELSIF/CASE above
        start = idx
        for j in range(idx, max(-1, idx-70), -1):
            t = lines[j].strip().lower()
            if t.startswith("if ") or t.startswith("elsif ") or t.startswith("case ") or t.startswith("when "):
                start = j
                break
        # include until END IF (nesting best-effort)
        end = min(len(lines)-1, idx)
        depth = 0
        for k in range(start, min(len(lines), start+max_lines)):
            ln = lines[k]
            if re.match(r"^\s*if\b", ln, flags=re.I):
                depth += 1
            if re.match(r"^\s*end\s+if\b", ln, flags=re.I):
                depth = max(0, depth-1)
                end = k
                if depth == 0 and k >= idx:
                    break
        snippet = "\n".join(lines[start:end+1]).strip()
        if not snippet:
            lo = max(0, idx-5); hi = min(len(lines), idx+6)
            snippet = "\n".join(lines[lo:hi]).strip()
        return snippet

    # Per-target UI entries:
    canvas_logic: Dict[str, List[Dict[str, str]]] = {}
    item_logic: Dict[str, List[Dict[str, str]]] = {}
    block_logic: Dict[str, List[Dict[str, str]]] = {}

    def _add_logic(bucket: Dict[str, List[Dict[str,str]]], target: str, r: Dict[str,str]):
        src = r.get("source","")
        code = source_code_map.get(src, "") or ""
        cc = _strip_comments_only_preserve_strings(code) if code else ""
        line_idx = r.get("line_idx", None)
        stmt_text = (r.get('stmt','') or r.get('expr','') or '').strip()

        # If no explicit line idx, try exact stmt line match, then fallback to contains
        if line_idx is None and cc and stmt_text:
            for i, ln in enumerate(cc.splitlines()):
                if stmt_text == ln.strip():
                    line_idx = i
                    break
            if line_idx is None:
                st = stmt_text.lower()
                for i, ln in enumerate(cc.splitlines()):
                    if st and st in ln.lower():
                        line_idx = i
                        break

        # Snippet: if provided override use it, else extract IF context around the exact statement line (best-effort).
        if r.get('snippet_override'):
            snippet = r.get('snippet_override','')
        else:
            if cc and line_idx is not None and 0 <= line_idx < len(cc.splitlines()):
                snippet = extract_if_context_snippet(cc, cc.splitlines()[line_idx].strip())
            else:
                snippet = ""


        # If IF-context snippet does not include the actual statement, fallback to the statement itself.
        if stmt_text and snippet and (stmt_text not in snippet):
            snippet = stmt_text

        subprog = r.get('subprogram_hint','') or (_enclosing_subprogram_name(cc, line_idx) if (cc and line_idx is not None) else "")

        entry = {
            "target": target.upper(),
            "property": r.get("property",""),
            "value": r.get("value","") or "",
            "expr": r.get("expr","") or "",
            "stmt": stmt_text,
            "source": src,
            "snippet": snippet,
            "subprogram": subprog,
        }
        bucket.setdefault(target.upper(), []).append(entry)

    for r in ui_rules.get("canvases", []):
        _add_logic(canvas_logic, r.get("target",""), r)
    for r in ui_rules.get("items", []):
        _add_logic(item_logic, r.get("target",""), r)
    for r in ui_rules.get("blocks", []):
        _add_logic(block_logic, r.get("target",""), r)

    def _render_call_chain_for_pu(pu_name_upper: str, depth: int = 2) -> str:
        """
        Return HTML describing call chain for a PU that affects UI.
        depth=2 => callers and callers-of-callers.
        """
        lines = []
        direct_trigs = sorted(pu_called_by_trig.get(pu_name_upper, set()))
        direct_pus = sorted(pu_called_by_pu.get(pu_name_upper, set()))

        if not direct_trigs and not direct_pus:
            return ""

        def _anchors_for_callers(callers_pu: list, callers_trig: list):
            out=[]
            for ta in callers_trig:
                out.append(f'<a href="#{_h(ta)}">{_h(_label_for_anchor(ta))}</a>')
            for puu in callers_pu:
                a = pu_anchor_by_name.get(puu, "")
                if a:
                    out.append(f'<a href="#{_h(a)}">PU: {_h(pu_name_by_anchor.get(a, puu))}</a>')
            return ", ".join(out)

        lines.append("<div class='muted' style='margin-top:6px'><strong>Directly called from:</strong> " + _anchors_for_callers(direct_pus, direct_trigs) + "</div>")

        if depth >= 2 and direct_pus:
            upstream_bits=[]
            for caller_pu in direct_pus:
                up_trigs = sorted(pu_called_by_trig.get(caller_pu, set()))
                up_pus = sorted(pu_called_by_pu.get(caller_pu, set()))
                if not up_trigs and not up_pus:
                    continue
                upstream_bits.append("<li><strong>"+_h(caller_pu)+"</strong> called from: "+_anchors_for_callers(up_pus, up_trigs)+"</li>")
            if upstream_bits:
                lines.append("<div class='muted' style='margin-top:6px'><strong>Upstream callers (1 level):</strong><ul style='margin:6px 0 0 18px'>"+ "".join(upstream_bits) + "</ul></div>")
        return "".join(lines)

    def _render_logic_entries(entries: List[Dict[str,str]], heading: str, back_href: str = "", entry_id: str = "") -> str:
        if not entries:
            return ""
        if not any((e.get('snippet') or '').strip() for e in entries):
            return ""
        # merge entries by (source, subprogram, snippet) so same code appears once per routine
        merged = {}
        order = []
        for e in entries:
            src = e.get("source","")
            subp = e.get("subprogram","") or ""
            snip = (e.get("snippet") or "").strip()
            if not snip:
                continue
            key = (src, subp, snip)
            if key not in merged:
                merged[key] = {
                    "source": src,
                    "subprogram": subp,
                    "snippet": snip,
                    "effects": [],
                }
                order.append(key)
            merged[key]["effects"].append((e.get("property",""), e.get("value",""), e.get("expr","")))
        entries = [merged[k] for k in order]
        det_id = f' id="{_h(entry_id)}"' if entry_id else ""
        out=[f'<details class="mini"{det_id}><summary><strong>{_h(heading)}</strong></summary><div style="padding:8px 10px">']
        for e in entries:
            src = e.get("source","")
            where = f'<a href="#{_h(src)}">{_h(_label_for_anchor(src))}</a>' if src else ""
            effects = []
            seen_eff=set()
            for p,v,_expr in e.get("effects", []):
                key=(p,v)
                if key in seen_eff: 
                    continue
                seen_eff.add(key)
                if p and v:
                    effects.append(f"{p} = {v}")
                elif p:
                    effects.append(p)
            pv = " ; ".join([_h(x) for x in effects]) if effects else ""
            entry_box_id = f"{entry_id}-e{len(out)}" if entry_id else ""
            box_id_attr = f" id=\"{_h(entry_box_id)}\"" if entry_box_id else ""
            out.append(f'<div{box_id_attr} style="margin:8px 0; padding:10px; border:1px solid rgba(255,255,255,.08); border-radius:10px; background:rgba(255,255,255,.02)">')
            if pv:
                out.append(f'<div><span class="pill">{pv}</span> <span class="muted">in</span> {where}</div>')
            else:
                out.append(f'<div><span class="muted">in</span> {where}</div>')
            if src:
                out.append(f"<div class='muted' style='margin-top:6px'><strong>Program unit:</strong> {_h(_label_for_anchor(src))}</div>")
            if e.get('subprogram'):
                out.append(f"<div class='muted' style='margin-top:2px'><strong>Function/Procedure:</strong> {_h(e['subprogram'])}</div>")

            # If the source is a program unit, add call-chain info
            if src in pu_name_by_anchor:
                pu_name_upper = pu_name_by_anchor[src].upper()
                chain_html = _render_call_chain_for_pu(pu_name_upper, depth=2)
                if chain_html:
                    out.append("<details class='mini' style='margin-top:8px'><summary><span class='pill'>Call chain</span></summary>")
                    out.append("<div style='padding:6px 10px'>"+chain_html+"</div>")
                    out.append("</details>")

            if e.get("snippet"):
                out.append('<details class="mini" style="margin-top:8px"><summary><span class="pill">IF context</span></summary>')
                in_line = _label_for_anchor(src)
                if e.get('subprogram'):
                    in_line = in_line + ' :: ' + e['subprogram']
                out.append(f"<div class='muted' style='padding:6px 10px'><strong>In:</strong> {_h(in_line)}</div>")
                out.append('<pre class="code"><code>'+_h(e["snippet"])+'</code></pre>')
                out.append('</details>')

            out.append('</div>')

        if back_href:
            out.append(f'<div style="margin-top:6px"><a class="backlink" href="{_h(back_href)}">↩ back</a></div>')
        out.append('</div></details>')
        return "\n".join(out)


    canvas_names_for_nav = sorted(canvas_actions.keys())

    conditional_canvases_html = ""
    if canvas_actions:
        # Build section, collapsible per canvas
        parts = ["""
<section id="conditional-canvases" class="section">
  <details>
    <summary>Canvas Visibility / Conditional Display</summary>
    <div class="card">
      <p class="muted">These canvases/views are shown/hidden by reachable code.</p>
"""]

        for cname in sorted(canvas_actions.keys()):
            actions = canvas_actions[cname]
            known = "Canvas" if cname in canvas_names else "View/Unknown"
            meta = canvas_meta.get(cname, {}) if "canvas_meta" in locals() else {}
            frame_title = meta.get("frame_title","") if isinstance(meta, dict) else ""
            fields = items_by_canvas.get(cname, []) if "items_by_canvas" in locals() else []
            frame_html = f'<div class="muted" style="padding:6px 10px">FrameTitle: <strong>{_h(frame_title)}</strong></div>' if frame_title else ""
            fields_html = ("<div class=\"muted\" style=\"padding:0 10px 6px\">Fields on canvas:</div>" + "<div class=\"chips\">" + "".join([f"<span class=\"chip\"><code>{_h(f)}</code></span>" for f in sorted(fields)]) + "</div>") if fields else ""
            parts.append(f"""
      <details class="mini" id="canvas-{_slug(cname)}">
        <summary><strong>{_h(cname)}</strong> <span class="pill">{_h(known)}</span></summary>
        {frame_html}
        {fields_html}
        {_render_logic_entries(canvas_logic.get(cname.upper(), []), 'UI logic', f'#canvas-{_slug(cname)}', entry_id=f'canvas-ui-{_slug(cname)}')}
        <div class="tablewrap">
          <table class="mini-table">
            <thead><tr><th>Action</th><th>Where</th></tr></thead>
            <tbody>
""")
            for kind, detail, src_label, src_anchor in actions:
                action_txt = kind
                if detail:
                    action_txt = f"{kind} ({detail})"
                where_link = f"<a href=\"{_h(src_anchor)}\">{_h(src_label)}</a>" if src_anchor else _h(src_label)
                parts.append(f"<tr><td>{_h(action_txt)}</td><td>{where_link}</td></tr>\n")
            parts.append("""
            </tbody>
          </table>
        </div>
      </details>
""")
        parts.append("""
    </div>
  </details>
</section>
""")
        conditional_canvases_html = "".join(parts)
    # UI logic extraction (show/hide/enable/disable) from reachable code
    # Build source code map with stable anchors that exist in report
    # Blocks sections + collect nav flags
    blocks_parts = []
    block_nav_flags: Dict[str, Dict[str, bool]] = {}

    for bname in block_names:
        items = items_by_block.get(bname, [])
        if not items:
            continue
        bslug = _slug(bname)

        # Precompute per-block lov/val/button existence
        lov_items = [it for it in items if it.full_name.upper() in lov_branches and lov_branches[it.full_name.upper()].strip()]
        val_entries = []
        for it in items:
            chk = validation_map.get(it.full_name.upper())
            if chk:
                code = find_chk_code(chk)
                if code.strip():
                    val_entries.append((chk, code))
        btn_items = [it for it in items if it.item_type == "Push Button" and any(t.owner_name.upper() == it.full_name.upper() for t in item_triggers)]

        has_options = False
        for it_el in parser.form.xpath(f".//f:Block[@Name='{bname}']//f:Item", namespaces=NS):
            ittype = it_el.get("ItemType") or ("Text Item" if (it_el.get("CanvasName") or "").strip() else "")
            if ittype in ("List Item", "Radio Group", "Check Box"):
                if ittype in ("List Item", "Radio Group"):
                    if it_el.findall(".//f:ListItemElement", namespaces=NS):
                        has_options = True
                        break
                else:
                    if (it_el.get("CheckedValue") or it_el.get("UncheckedValue") or it_el.get("InitializeValue")):
                        has_options = True
                        break

        block_nav_flags[bname] = {
            "options": has_options,
            "lov": bool(lov_items),
            "validations": bool(val_entries),
            "buttons": bool(btn_items),
            "ui_logic": False,
        }

        # Fields table rows
        has_canvas_col = any(it.full_name.upper() in item_canvas_map for it in items)
        # primary canvas for this block (most frequent) for 'Canvas link' filtering
        _c_counts = {}
        for _it in items:
            _c = item_canvas_map.get(_it.full_name.upper(), '')
            if _c:
                _c_counts[_c] = _c_counts.get(_c, 0) + 1
        primary_canvas = max(_c_counts, key=_c_counts.get) if _c_counts else ''
        rows = []
        for it in items:
            links = []
            full = it.full_name.upper()
            canvas = item_canvas_map.get(full, "")
            # UI Logic / Canvas links (only when relevant)
            if full in item_logic:
                links.append(f'<a href="#ui-{bslug}-{_slug(full)}" class="ui-link">UI Logic</a>')
            if canvas and primary_canvas and canvas != primary_canvas:
                # canvas link shown in Canvas column (not in links)
                pass
            if has_canvas_col:
                if canvas and primary_canvas and canvas != primary_canvas:
                    canvas_td = f"<td><a href=\"#canvas-{_slug(canvas)}\" class=\"inline-link\">{_h(canvas)}</a></td>"
                elif canvas:
                    canvas_td = f"<td>{_h(canvas)}</td>"
                else:
                    canvas_td = "<td></td>"
            else:
                canvas_td = ""

            if full in lov_branches and lov_branches[full].strip():
                links.append(f'<a href="#lov-{_slug(full)}" data-expand="1">LOV</a>')

            chk = validation_map.get(full)
            if chk:
                chk_code = find_chk_code(chk)
                if chk_code.strip():
                    links.append(f'<a href="#val-{_slug(chk)}" data-expand="1">{_h(chk)}</a>')

            if it.item_type in ("List Item", "Radio Group", "Check Box") and has_options:
                links.append(f'<a href="#opt-{_slug(full)}" data-expand="1">Options</a>')

            if any(t.owner_name.upper() == full for t in item_triggers):
                links.append(f'<a href="#btn-{_slug(full)}" data-expand="1">Trigger</a>')

            rows.append(f"""
<tr>
  <td>{_h(full)}</td>
  <td>{_h(it.prompt)}</td>
  {canvas_td}
  <td>{_h(it.enabled)}</td>
  <td>{_h(it.displayed)}</td>
  <td>{_h(it.required)}</td>
  <td>{_h(it.max_length)}</td>
  <td>{_h(it.item_type)}</td>
  <td>{_h(it.datatype)}</td>
  <td>{", ".join(links) if links else ""}</td>
</tr>
""")

        hdr_canvas_th = "<th>Canvas</th>" if has_canvas_col else ""
        fields_html = f"""
<section id="block-{bslug}" class="section">
  <details open>
    <summary>{_h(bname)}</summary>

    <div class="card" id="block-{bslug}-fields">
      <details open>
        <summary>Fields</summary>
        <div class="tablewrap">
          <table class="tbl">
            <thead>
              <tr>
                <th>Item name</th>
                <th>Title/Label</th>
                {hdr_canvas_th}
                <th>Enabled</th>
                <th>Displayed</th>
                <th>Required</th>
                <th>Max Length</th>
                <th>Type</th>
                <th>Datatype</th>
                <th>Links to code</th>
              </tr>
            </thead>
            <tbody>
              {''.join(rows)}
            </tbody>
          </table>
        </div>
      </details>
    </div>
""".rstrip()

        # Options
        options_html = ""
        if has_options:
            options_parts = [f"""
    <div class="card" id="block-{bslug}-options">
      <details>
        <summary>Options</summary>
"""]
            for it_el in parser.form.xpath(f".//f:Block[@Name='{bname}']//f:Item", namespaces=NS):
                itname = it_el.get("Name") or ""
                full = f"{bname}.{itname}".upper()
                ittype = it_el.get("ItemType") or ("Text Item" if (it_el.get("CanvasName") or "").strip() else "")
                if ittype not in ("List Item", "Radio Group", "Check Box"):
                    continue

                if ittype in ("List Item", "Radio Group"):
                    elems = it_el.findall(".//f:ListItemElement", namespaces=NS)
                    if not elems:
                        continue
                    options_parts.append(f"""
        <details class="mini" id="opt-{_slug(full)}">
          <summary><strong>{_h(full)}</strong> <span class="pill">Options</span></summary>
          <div class="minihdr"><a class="back" href="#block-{bslug}">↩ back to block</a></div>
          <div class="tablewrap">
            <table class="tbl mini">
              <thead><tr><th>Index</th><th>Name</th><th>Value</th></tr></thead>
              <tbody>
                {''.join(f"<tr><td>{_h(e.get('Index') or '')}</td><td>{_h(e.get('Name') or '')}</td><td>{_h(e.get('Value') or '')}</td></tr>" for e in elems)}
              </tbody>
            </table>
          </div>
        </details>
""")
                else:  # Check Box
                    cv = it_el.get("CheckedValue") or ""
                    uv = it_el.get("UncheckedValue") or ""
                    iv = it_el.get("InitializeValue") or ""
                    if not (cv or uv or iv):
                        continue
                    options_parts.append(f"""
        <details class="mini" id="opt-{_slug(full)}">
          <summary><strong>{_h(full)}</strong> <span class="pill">Options</span></summary>
          <div class="minihdr"><a class="back" href="#block-{bslug}">↩ back to block</a></div>
          <div class="tablewrap">
            <table class="tbl mini">
              <thead><tr><th>CheckedValue</th><th>UncheckedValue</th><th>InitializeValue</th></tr></thead>
              <tbody><tr><td>{_h(cv)}</td><td>{_h(uv)}</td><td>{_h(iv)}</td></tr></tbody>
            </table>
          </div>
        </details>
""")
            options_parts.append("""
      </details>
    </div>
""")
            options_html = "".join(options_parts)

        # LOV
        lov_html = ""
        if lov_items:
            lov_parts = [f"""
    <div class="card" id="block-{bslug}-lov">
      <details>
        <summary>LOV</summary>
"""]
            for it in lov_items:
                full = it.full_name.upper()
                code = lov_branches[full]
                lov_parts.append(f"""
        <details class="mini" id="lov-{_slug(full)}">
          <summary><strong>{_h(full)}</strong> <span class="pill">LOV</span></summary>
          <div class="minihdr"><a class="back" href="#block-{bslug}">↩ back to block</a></div>
          <div class="codewrap">
            <button class="copy" data-copy="code">Copy</button>
            <pre><code>{_h(code)}</code></pre>
          </div>
        </details>
""")
            lov_parts.append("""
      </details>
    </div>
""")
            lov_html = "".join(lov_parts)

        # Validations
        validations_html = ""
        if val_entries:
            val_parts = [f"""
    <div class="card" id="block-{bslug}-validations">
      <details>
        <summary>Validations</summary>
"""]
            for chk, code in val_entries:
                val_parts.append(f"""
        <details class="mini" id="val-{_slug(chk)}">
          <summary><strong>{_h(chk)}</strong> <span class="pill">Validation</span></summary>
          <div class="minihdr"><a class="back" href="#block-{bslug}">↩ back to block</a></div>
          <div class="codewrap">
            <button class="copy" data-copy="code">Copy</button>
            <pre><code>{_h(code)}</code></pre>
          </div>
        </details>
""")
            val_parts.append("""
      </details>
    </div>
""")
            validations_html = "".join(val_parts)

        # Buttons/Triggers
        buttons_html = ""
        if btn_items:
            btn_parts = [f"""
    <div class="card" id="block-{bslug}-buttons">
      <details>
        <summary>Buttons/Triggers</summary>
"""]
            for it in btn_items:
                full = it.full_name.upper()
                its_trigs = [t for t in item_triggers if t.owner_name.upper() == full]
                if not its_trigs:
                    continue
                btn_parts.append(f"""
        <details class="mini" id="btn-{_slug(full)}">
          <summary><strong>{_h(full)}</strong> <span class="pill">{_h(it.prompt)}</span></summary>
          <div class="minihdr"><a class="back" href="#block-{bslug}">↩ back to block</a></div>
""")
                for t in its_trigs:
                    btn_parts.append(render_trigger_details(t, uid=f"trig-{_slug(t.owner_name)}-{_slug(t.name)}"))
                btn_parts.append("</details>")
            btn_parts.append("""
      </details>
    </div>
""")
            buttons_html = "".join(btn_parts)

        
        # UI logic for items/buttons in this block (from reachable code)
        ui_logic_entries = []
        for it in items:
            key = it.full_name.upper()
            if key in item_logic:
                ui_logic_entries.append((key, item_logic[key]))
        # also include block-level logic
        blk_key = bname.upper()
        blk_logic_entries = block_logic.get(blk_key, [])

        ui_logic_html = ""
        if ui_logic_entries or blk_logic_entries:
            parts_ui = [f"""
  <details class="sub" id="block-{_slug(bname)}-ui-logic">
    <summary>UI logic</summary>
    <div class="card">
"""]
            if blk_logic_entries:
                parts_ui.append(_render_logic_entries(blk_logic_entries, f"Block: {bname}", f"#block-{_slug(bname)}", entry_id=f"ui-{_slug(bname)}-block"))
            for (k, entries) in ui_logic_entries:
                parts_ui.append(_render_logic_entries(entries, k, f"#block-{_slug(bname)}", entry_id=f"ui-{_slug(bname)}-{_slug(k)}"))
            parts_ui.append("    </div>\n  </details>\n")
            ui_logic_html = "\n".join(parts_ui)
            block_nav_flags[bname]["ui_logic"] = True
        blocks_parts.append(fields_html + options_html + lov_html + validations_html + ui_logic_html + buttons_html + "\n  </details>\n</section>\n")

    # Build nav AFTER determining flags so sidebar doesn't show missing sections
    nav_parts = []
    nav_parts.append('<details class="navcat" open><summary>Overview</summary><ul><li><a data-nav=\'1\' href="#overview">Overview</a></li></ul></details>')
    nav_parts.append('<details class="navcat"><summary>Program Units</summary><ul><li><a data-nav=\'1\' href="#program-units">Program Units</a></li></ul></details>')
    if global_triggers_html:
        nav_parts.append('<details class="navcat"><summary>Global Triggers</summary><ul><li><a data-nav=\'1\' href="#global-triggers">Global Triggers</a></li></ul></details>')

    if conditional_canvases_html:
        nav_parts.append('<details class="navcat"><summary>Conditional Canvases</summary><ul>')
        for cname in canvas_names_for_nav:
            ui_link = ''
            if canvas_logic.get(cname.upper()):
                ui_link = f"<li><a data-nav='1' href='#canvas-ui-{_slug(cname)}'>UI Logic</a></li>"
            nav_parts.append(
                f"<li><details class='navsub'><summary><a data-nav='1' href='#canvas-{_slug(cname)}'>{_h(cname)}</a></summary>"
                f"<ul class='subnav'>{ui_link}</ul></details></li>"
            )
        nav_parts.append('</ul></details>')

    nav_parts.append('<details class="navcat"><summary>Blocks</summary><ul>')
    blocks_nav = [bn for bn in block_names if items_by_block.get(bn)]
    for bname in blocks_nav:
        bslug = _slug(bname)
        flags = block_nav_flags.get(bname, {})
        nav_parts.append(f"<li><details class='navsub'><summary><a data-nav='1' href='#block-{bslug}'>{_h(bname)}</a></summary><ul class='subnav'>")
        nav_parts.append(f"<li><a data-nav='1' href='#block-{bslug}-fields'>Fields</a></li>")
        if flags.get('options'): nav_parts.append(f"<li><a data-nav='1' href='#block-{bslug}-options'>Options</a></li>")
        if flags.get('lov'): nav_parts.append(f"<li><a data-nav='1' href='#block-{bslug}-lov'>LOV</a></li>")
        if flags.get('validations'): nav_parts.append(f"<li><a data-nav='1' href='#block-{bslug}-validations'>Validations</a></li>")
        if flags.get('buttons'): nav_parts.append(f"<li><a data-nav='1' href='#block-{bslug}-buttons'>Buttons/Triggers</a></li>")
        if flags.get('ui_logic'): nav_parts.append(f"<li><a data-nav='1' href='#block-{bslug}-ui-logic'>UI Logic</a></li>")
        nav_parts.append('</ul></details></li>')
    nav_parts.append('</ul></details>')
    nav_html = "".join(nav_parts)

    content_html = overview_html + "\n" + program_units_html + "\n" + global_triggers_html + "\n" + conditional_canvases_html + "\n" + "".join(blocks_parts)

    template_html = Path(template_path).read_text(encoding="utf-8", errors="replace")
    builder = HtmlReportBuilder(template_html)
    out_html = builder.build(parser.module_name, parser.module_title, nav_html, content_html)

    Path(output_html_path).write_text(out_html, encoding="utf-8")
    log(f"Done. Wrote: {output_html_path}")
    def extract_canvas_meta(self) -> Dict[str, Dict[str, str]]:
        """
        Canvas metadata: FrameTitle, Window etc. Best-effort (namespace-aware).
        In many exports, FrameTitle is stored on a Graphics child element inside the Canvas.
        """
        canvases: Dict[str, Dict[str, str]] = {}
        # detect namespace
        ns = {}
        if self.root.tag.startswith("{") and "}" in self.root.tag:
            uri = self.root.tag.split("}")[0].strip("{")
            ns = {"f": uri}

        canv_xpath = ".//f:Canvas" if ns else ".//Canvas"
        gfx_tag = "f:Graphics" if ns else "Graphics"

        for c in self.root.findall(canv_xpath, ns):
            name = (c.get("Name") or c.get("name") or "").strip()
            if not name:
                continue
            window = (c.get("WindowName") or c.get("windowName") or c.get("Window") or "").strip()
            frame_title = ""

            g = c.find(gfx_tag, ns)
            if g is not None:
                frame_title = (g.get("FrameTitle") or g.get("frameTitle") or "").strip()

            canvases[name.upper()] = {"name": name, "frame_title": frame_title, "window": window}
        return canvases


    def extract_items_by_canvas(self) -> Dict[str, list]:
        """
        Map canvas name -> list of item full names (BLOCK.ITEM) placed on that canvas.
        Namespace-aware: Item has attribute CanvasName in many exports.
        """
        out: Dict[str, list] = {}
        ns = {}
        if self.root.tag.startswith("{") and "}" in self.root.tag:
            uri = self.root.tag.split("}")[0].strip("{")
            ns = {"f": uri}

        block_xpath = ".//f:Block" if ns else ".//Block"
        item_xpath = ".//f:Item" if ns else ".//Item"

        for b in self.root.findall(block_xpath, ns):
            bname = (b.get("Name") or b.get("name") or "").strip()
            if not bname:
                continue
            for it in b.findall(item_xpath, ns):
                iname = (it.get("Name") or it.get("name") or "").strip()
                if not iname:
                    continue
                canvas = (it.get("CanvasName") or it.get("canvasName") or it.get("Canvas") or "").strip()
                if canvas:
                    out.setdefault(canvas.upper(), []).append(f"{bname}.{iname}")
        return out


    def extract_item_canvas_map(self) -> Dict[str, str]:
        """
        Map 'BLOCK.ITEM' -> CANVASNAME (upper). Best-effort.
        """
        m: Dict[str, str] = {}
        for b in self.form.findall(".//f:Block", namespaces=NS):
            bname = (b.get("Name") or "").strip()
            if not bname:
                continue
            for it in b.findall(".//f:Item", namespaces=NS):
                iname = (it.get("Name") or "").strip()
                if not iname:
                    continue
                canvas = (it.get("CanvasName") or "").strip()
                if canvas:
                    m[f"{bname}.{iname}".upper()] = canvas.upper()
        return m

"""LLM Memory 长期记忆库：OKF 式一概念一文件的纯函数层。

从 reasoning-wiki 的 okf.py / lint.py / build_graph.py 移植并裁剪：
- 类型体系改为 vxbot 的六类（user_profile 归入 entities/ 目录）
- 所有写入统一走 atomic_write() 原子替换
- 不含 embedding、不含 HTML 图谱、不含 success/failure 矛盾判定

本模块无 I/O 副作用（除显式写函数），不依赖 pydantic-ai，便于 100% 覆盖测试。
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

logger = logging.getLogger(__name__)

try:
    import yaml
except ImportError as exc:  # pragma: no cover - 环境缺依赖时给清晰提示
    raise SystemExit("需要 PyYAML：pip install pyyaml") from exc

# ── 类型体系 ──────────────────────────────────────────────────────────────

WIKI_TYPES = ("fact", "decision", "lesson", "entity", "user_profile", "skill")
TYPE_DIRS = {
    "fact": "facts",
    "decision": "decisions",
    "lesson": "lessons",
    "entity": "entities",
    "user_profile": "entities",  # 用户画像归入 entities/，不单列目录
    "skill": "skills",
}
INDEX_INJECT_LINES = 500  # index.md 注入上下文的默认行数上限
SKILL_ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")  # kebab-case skill ID
SKILL_RESOURCE_DIRS = ("scripts", "references", "assets")
SKILL_USAGE_LOG = "skills-usage.jsonl"  # 相对 state_dir 的调用日志

# 内置技能：随 init_bundle 自动落盘到 skills/，不占用 system prompt。
# 模型需要时通过 use_skill("schedule-jobs") 按需加载。
BUILTIN_SKILLS: dict[str, str] = {
    "schedule-jobs": """---
type: skill
title: 定时任务（schedule_job）用法
description: 用 schedule_job 创建定时/周期任务，cancel_schedule 取消，list_schedules 查看
tags: [schedule, cron, timer, 定时任务]
sources:
  - resource: "builtin://vxbot/schedule-jobs"
generated:
  by: vxbot
  at: "2026-12-16T00:00:00+00:00"
status: stable
---

# 定时任务用法（schedule_job / cancel_schedule / list_schedules）

用户说「X 秒后提醒」「每天某时做某事」时用这三个工具。注意脚本会后台自动运行并可能调用模型产生费用，只创建来源可信的脚本。

- schedule_job(type, name, py_script_path, kwargs, mode="prompt", on_error="silent", remark="", start_time=None, end_time=None, target=None)。
  id 由系统生成并返回；name 必须唯一；remark 写清「为什么设这个任务」便于以后追查。
- type + kwargs：once={"at": Unix时间戳}；interval={"seconds": 秒数}；
  cron={"expr": "秒 分 时 日 月 周"}，6 字段，支持 * / 单值 / 逗号列表 / */N 步长。
  示例："0 0 9 * * *" = 每天 09:00:00；"*/5 * * * * *" = 每 5 秒。
- 必须先写脚本：用 write_file 写一个 .py 脚本（保存在工作目录内），脚本的 stdout 就是消息内容或交给模型的提示词；
  脚本可通过环境变量 VXBOT_JOB_ID / VXBOT_JOB_NAME / VXBOT_JOB_TARGET 知道自己是谁。
- mode="notify"：脚本 stdout 直接发给用户，不调用模型（零成本、内容不被改写）；
  mode="prompt"：stdout 作为提示词交给模型，模型结论发给用户。
- 脚本无输出则不调用模型、不发消息；on_error="notify" 可在脚本失败/超时时收到报警。
- start_time/end_time 为 Unix 时间戳有效期，留空不限；取消用 cancel_schedule(id 或 name)，查看用 list_schedules。
"""
}


def _ensure_builtin_skills(bundle: Path) -> bool:
    """确保内置技能页存在（幂等）；有新增返回 True。不改动已有同名技能。"""
    skills_dir = Path(bundle) / "skills"
    skills_dir.mkdir(parents=True, exist_ok=True)
    changed = False
    for sid, text in BUILTIN_SKILLS.items():
        path = skills_dir / f"{sid}.md"
        if not path.exists():
            atomic_write(path, text)
            changed = True
    return changed


INDEX_GROUPS = (
    ("fact", "事实"),
    ("decision", "决策"),
    ("lesson", "教训"),
    ("entity", "实体与用户画像"),
    ("skill", "技能"),
)

DATE_RE = r"\d{4}-\d{2}-\d{2}"
RFC3339_RE = r"\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2})?(\.\d+)?([+-]\d{2}:\d{2}|Z))?"
MD_LINK_RE = re.compile(r"\[([^\]]*)\]\(([^)]+)\)")
WIKI_LINK_RE = re.compile(r"\[\[([^\]|]+)(?:\|[^\]]*)?\]\]")
SECRET_PATTERNS = [
    re.compile(r"b3647ac3-[0-9a-f-]+", re.I),
    re.compile(r"(?i)(token|password|passwd|secret)\s*[:=]\s*[\"']?\S{8,}"),
    re.compile(r"qyapi\.weixin\.qq\.com\S*key="),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
]

# 串行化整个"改页面 → 改 index → 改 log → 改 graph"事务（审核决策 #5）
_WRITE_LOCK = threading.RLock()


# ── 路径与写入 ────────────────────────────────────────────────────────────


def _rewrite_legacy_text(root: Path) -> None:
    """迁移旧 wiki/ 时改写框架生成的文案（只动这几个文件，不动用户正文）。"""
    for name in ("index.md", "SCHEMA.md", "log.md", "graph.json"):
        path = root / name
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:  # pragma: no cover - 迁移时文件不可读
            continue
        updated = text.replace("Wiki", "Memory").replace("wiki", "memory")
        if updated != text:
            try:
                atomic_write(path, updated)
            except OSError:  # pragma: no cover - 迁移失败不影响启动
                pass


def memory_root(state_dir: Path) -> Path:
    """记忆库根目录：<state_dir>/memory/；旧 <state_dir>/wiki/ 自动迁移并改写文案。

    若目标目录已存在（例如旧任务级 memory.md 留下的），把 wiki/ 的内容并入，
    而不是跳过迁移导致长期知识不可见。
    """
    base = Path(state_dir)
    target = base / "memory"
    legacy = base / "wiki"
    if legacy.is_dir() and not (target / "index.md").exists():
        try:
            if target.exists():
                for item in legacy.iterdir():
                    dest = target / item.name
                    if not dest.exists():
                        item.rename(dest)
                legacy.rmdir()
            else:
                legacy.rename(target)
            _rewrite_legacy_text(target)
            logger.info("已将旧 wiki/ 迁移为 memory/：%s", target)
        except OSError:  # pragma: no cover - 迁移失败时退回旧目录，避免数据不可见
            return legacy
    return target


# 兼容别名：内部与旧调用方仍可通过 wiki_root() 拿到同一个根路径
wiki_root = memory_root


def atomic_write(path: Path, text: str) -> None:
    """原子写入：先写同目录唯一 .tmp 文件，再 os.replace 替换目标。

    所有页面/index/log/graph 写入都必须走这里，禁止 open(path, 'w') 原地截写。
    临时文件名带 uuid，避免同进程并发写同一目标时互相覆盖/删掉对方的 tmp
    （issue #9：pid 同名 tmp 竞态导致 os.replace FileNotFoundError）。
    """
    path = Path(path)
    for attempt in range(10):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=f".{uuid4().hex}.tmp")
            tmp = Path(tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(text)
                os.replace(tmp, path)
            finally:
                # 只清理自己创建的 tmp，不按 pid 拼共享名（避免 TOCTOU 误删他人文件）
                if tmp.exists():  # pragma: no cover - 写入失败的清理
                    try:
                        tmp.unlink()
                    except OSError:  # Windows 句柄未释放，交给系统回收
                        pass
            return
        except PermissionError:  # pragma: no cover - Windows 并发写同目标：短暂文件锁，重试
            if attempt == 9:  # pragma: no cover - 10 次重试仍失败（极端 IO 故障）
                raise
            time.sleep(0.01 * (attempt + 1))


# ── frontmatter（PyYAML 安全生成/解析） ───────────────────────────────────


def _norm_yaml(v: Any) -> Any:
    if isinstance(v, dict):
        return {str(k): _norm_yaml(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_norm_yaml(x) for x in v]
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    return v


def parse_frontmatter(text: str) -> dict[str, Any] | None:
    """解析 ``---`` 包裹的 YAML frontmatter；无 frontmatter 或解析失败返回 None。"""
    if not text.startswith("---\n"):
        return None
    end = text.find("\n---", 4)
    if end < 0:
        return None
    try:
        data = yaml.safe_load(text[4:end])
    except yaml.YAMLError:
        return None
    return _norm_yaml(data) if isinstance(data, dict) else None


def split_frontmatter(text: str) -> tuple[dict[str, Any] | None, str]:
    """拆出 frontmatter 字典与正文；无 frontmatter 时返回 (None, text)。"""
    fm = parse_frontmatter(text)
    if fm is None:
        return None, text
    end = text.find("\n---", 4)
    return fm, text[end + 4 :].lstrip("\n")


def render_frontmatter(fields: dict[str, Any]) -> str:
    """用 PyYAML 生成 frontmatter 块（禁止 f-string 手工拼接）。"""
    dump = yaml.safe_dump(_norm_yaml(fields), allow_unicode=True, sort_keys=False, default_flow_style=False)
    return "---\n" + dump + "---\n\n"


# ── 类型/命名/路径 ────────────────────────────────────────────────────────


def normalize_type(raw: Any) -> str:
    """大小写不敏感归一为小写类型名。"""
    return str(raw or "").strip().lower()


def type_dir(t: str) -> str:
    """类型 → 目录名；未知类型原样返回。"""
    return TYPE_DIRS.get(normalize_type(t), str(t))


def slugify(title: str) -> str:
    """把标题变成安全 slug，最长 40 字符。

    只保留字母数字、中文和连字符，其余（含全角冒号、引号、括号等）一律折叠成 `-`。
    """
    s = re.sub(r"[^\w一-鿿-]+", "-", str(title).strip(), flags=re.UNICODE)
    s = re.sub(r"-{2,}", "-", s).strip("-")
    return s[:40].strip("-") or "untitled"


def page_id(path: Path, bundle: Path) -> str:
    """页面 id = 相对 bundle 的路径去掉 .md 后缀。"""
    rel = Path(path).resolve().relative_to(Path(bundle).resolve()).as_posix()
    return rel[:-3] if rel.endswith(".md") else rel


def is_followable(v: str) -> bool:
    """是否是需要检查存在性的路径类值（URI/纯名字不检查）。"""
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", v):  # 含 Windows 盘符
        return False
    return v.startswith("/") or v.startswith(".") or "/" in v


def resolve(value: str, base_dir: Path, bundle: Path) -> Path | None:
    """OKF 路径解析：URI → None；/ → bundle 根；其余 → 文件所在目录；bundle 外 → None。"""
    value = value.split("#", 1)[0].strip()
    if not value or not is_followable(value):
        return None
    bundle = Path(bundle).resolve()
    if value.startswith("/"):
        p = (bundle / value[1:]).resolve()
    else:
        p = (Path(base_dir) / value).resolve()
        if not p.exists():
            fallback = (bundle / value).resolve()
            try:
                fallback.relative_to(bundle)
            except ValueError:
                fallback = None
            root_part = value.split("/", 1)[0]
            if fallback is not None and fallback.exists() and (bundle / root_part).exists():
                p = fallback
    try:
        p.relative_to(bundle)
    except ValueError:
        return None
    return p


# ── 页面扫描与链接 ────────────────────────────────────────────────────────


def iter_pages(bundle: Path) -> Any:
    """遍历六类目录下的所有 .md 页面，产出 (path, frontmatter, text)。

    跳过 index.md / log.md 等保留文件；user_profile 与 entity 同在 entities/ 目录，
    按目录去重遍历，避免重复产出。
    """
    seen_dirs: set[str] = set()
    for t in WIKI_TYPES:
        d = Path(bundle) / type_dir(t)
        rel = d.as_posix()
        if rel in seen_dirs or not d.is_dir():
            continue
        seen_dirs.add(rel)
        for f in sorted(d.rglob("*.md")):
            if f.name in ("index.md", "log.md"):
                continue
            text = f.read_text(encoding="utf-8")
            yield f, parse_frontmatter(text), text


def extract_links(text: str) -> list[tuple[str, str]]:
    """提取正文链接：markdown 链接 (md) 与 [[wikilink]] (wiki)。"""
    out = [(m.group(2).strip(), "md") for m in MD_LINK_RE.finditer(text)]
    out += [(m.group(1).strip(), "wiki") for m in WIKI_LINK_RE.finditer(text)]
    return out


_TRUST_ORDER = ("unverified", "machine-confirmed", "human-reviewed")


def trust_tier_of(fm: dict[str, Any] | None) -> str:
    """信任分级：verified[].by 以 human: 开头 → human-reviewed；有 verified → machine-confirmed。"""
    verified = (fm or {}).get("verified")
    if not verified:
        return "unverified"
    items = verified if isinstance(verified, list) else [verified]
    for v in items:
        if isinstance(v, dict) and str(v.get("by", "")).startswith("human:"):
            return "human-reviewed"
    return "machine-confirmed"


# ── 操作日志 ──────────────────────────────────────────────────────────────


def append_log(bundle: Path, action: str, text: str) -> None:
    """按日期分组、最新在前追加一条操作日志（读旧内容 + 追加 + 原子替换）。"""
    line = f"* **{action}**: {text}"
    heading = f"## {datetime.now().strftime('%Y-%m-%d')}"
    log = Path(bundle) / "log.md"
    lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else ["# 操作日志", ""]
    for i, line_text in enumerate(lines):
        if line_text == heading:
            j = i + 1
            while j < len(lines) and not lines[j].startswith("## "):
                j += 1
            lines.insert(j, line)
            break
    else:
        insert_at = len(lines)
        for i, line_text in enumerate(lines):
            if re.fullmatch(r"## \d{4}-\d{2}-\d{2}", line_text) and line_text < heading:
                insert_at = i
                break
        lines[insert_at:insert_at] = [heading, line, ""]
    atomic_write(log, "\n".join(lines).rstrip("\n") + "\n")


def init_bundle(bundle: Path) -> None:
    """初始化 memory 目录：六类目录（5 个物理目录）+ SCHEMA.md + 空 index/log + 内置技能。"""
    bundle = Path(bundle)
    for t in WIKI_TYPES:
        (bundle / type_dir(t)).mkdir(parents=True, exist_ok=True)
    (bundle / "raw").mkdir(parents=True, exist_ok=True)
    if not (bundle / "SCHEMA.md").exists():
        atomic_write(bundle / "SCHEMA.md", _default_schema())
    seeded_skill = _ensure_builtin_skills(bundle)
    if seeded_skill or not (bundle / "index.md").exists():
        rebuild_index(bundle)
    if not (bundle / "log.md").exists():
        atomic_write(bundle / "log.md", "# 操作日志\n")
    append_log(bundle, "Init", f"初始化 memory 于 {bundle.as_posix()}")


def _default_schema() -> str:
    """默认 schema 文本，供 agent 遵循。"""
    return """# Memory 写入规范

1. 一概念一文件，禁止把多个事实塞进一个文件。
2. 文件放对目录：fact/facts、decision/decisions、lesson/lessons、
   entity 与 user_profile/entities、skill/skills。
3. frontmatter 必填：type/title/description/tags/sources/generated；
   可选 status/stable|deprecated、stale_after、superseded_by、verified。
4. 正文固定小节：## Trigger Conditions / ## Actions / ## Relationships / ## Source。
5. 必须写 sources[].resource 指向 raw/ 下的原始资料。
6. 用户说「记住」的，verified[].by 用 human: 前缀。
7. 写完必须同步 index.md 与 log.md（由 write_page 自动完成）。
8. 禁止把 API key/token/密码写进 memory。
9. skill 类写成单文件 skills/<name>.md：description 写清「何时用」，
   ## Trigger Conditions 写触发场景，## Actions 写编号步骤（可引用
   skills/scripts/<name>_*.py、skills/references/<name>_*.md、skills/assets/<name>_* 资源）；
   三资源目录共用，资源文件名以 <name> 前缀命名便于关联。模型用 use_skill(id) 加载全文。
"""


# ── 页面写入与索引 ────────────────────────────────────────────────────────


def _page_path(bundle: Path, t: str, slug: str) -> Path:
    """页面文件名只用 slug，类型由所在目录表达（facts/decisions/...）。"""
    return Path(bundle) / type_dir(t) / f"{slug}.md"


def find_duplicate(bundle: Path, t: str, title: str, tags: list[str]) -> Path | None:
    """查重：同目录下按 slug 匹配，title 互为前缀也算同一页。

    同一实体的不同属性（「用户 A」与「用户 A 当前所在地：深圳」）应并到一页，
    而不是各写一条；已存在页面时调用方决定是否 overwrite。
    """
    want = str(title).strip().lower()
    want_slug = slugify(title).lower()
    if not want_slug or want_slug == "untitled":
        return None
    d = Path(bundle) / type_dir(t)
    if not d.is_dir():
        return None
    for path in sorted(d.rglob("*.md")):
        if path.name == f"{want_slug}.md":
            return path
        existing = parse_frontmatter(path.read_text(encoding="utf-8"))
        if existing and str(existing.get("title") or "").strip().lower() == want:
            return path
        ex_slug = slugify(str(existing.get("title") if existing else path.stem)).lower()
        if (
            ex_slug
            and ex_slug != "untitled"
            and (want_slug.startswith(ex_slug + "-") or ex_slug.startswith(want_slug + "-"))
        ):
            return path
    return None


def _append_attribute(path: Path, content: str, tags: list[str]) -> None:
    """把新属性并入已有页面的 Actions 小节，避免同一实体被拆成多页。"""
    fm, body = split_frontmatter(path.read_text(encoding="utf-8"))
    fm = fm or {}
    merged = set(str(t) for t in (fm.get("tags") or [])) | set(tags)
    if merged != set(fm.get("tags") or []):
        fm["tags"] = sorted(merged)
    marker = "## Actions"
    if marker in body:
        body = body.replace(marker, f"{marker}\n\n- {content}", 1)
    else:
        body = f"{body.rstrip()}\n\n{marker}\n\n- {content}\n"
    atomic_write(path, render_frontmatter(fm) + body)


def write_page(
    bundle: Path,
    t: str,
    title: str,
    content: str,
    *,
    description: str = "",
    tags: list[str] | None = None,
    source: str = "",
    source_title: str = "",
    verified_by: str = "",
    stale_days: int = 90,
    overwrite: bool = False,
) -> tuple[Path, bool]:
    """写入一页知识并同步 index/log。返回 (页面路径, 是否新建)。

    查重命中同标题时返回原页（幂等）；命中同实体的其他属性时把新属性并入原页，
    避免「用户 A」和「用户 A 当前所在地：深圳」各写一页。overwrite=True 时重建整页。
    """
    t = normalize_type(t)
    if t not in WIKI_TYPES:
        raise ValueError(f"非法类型 {t!r}，应为 {WIKI_TYPES}")
    tags = tags or []
    dup = find_duplicate(bundle, t, title, tags)
    if dup and not overwrite:
        want = str(title).strip().lower()
        if str((parse_frontmatter(dup.read_text(encoding="utf-8")) or {}).get("title") or "").strip().lower() == want:
            return dup, False
        with _WRITE_LOCK:
            _append_attribute(dup, content or description or title, tags)
            rebuild_index(bundle)
            append_log(bundle, "Merge", f"{t} | {title} → {dup.name}")
        return dup, False

    today = date.today()
    fields: dict[str, Any] = {
        "type": t,
        "title": title,
        "description": description or str(title),
        "tags": tags,
        "sources": [
            {"id": source_title or "manual", "resource": source or "raw/", "title": source_title or "手工录入"}
        ],
        "generated": {"by": "agent/vxbot", "at": datetime.now().astimezone().isoformat(timespec="seconds")},
        "status": "stable",
        "stale_after": date.fromordinal(today.toordinal() + stale_days).isoformat(),
    }
    if verified_by:
        fields["verified"] = [{"by": verified_by, "at": datetime.now().astimezone().isoformat(timespec="seconds")}]

    body = (
        f"## Trigger Conditions\n\n{description or '（待补：何时适用）'}\n\n"
        f"## Actions\n\n{content}\n\n"
        f"## Relationships\n\n（待补）\n\n"
        f"## Source\n\n{source or '（待补）'}\n"
    )
    text = render_frontmatter(fields) + body

    path = dup or _page_path(bundle, t, slugify(title))
    with _WRITE_LOCK:
        atomic_write(path, text)
        rebuild_index(bundle)
        append_log(bundle, "Ingest" if dup is None else "Update", f"{t} | {title}")
    return path, dup is None


def index_line_count(bundle: Path) -> int:
    """index.md 当前行数（不存在或不可读返回 0）。"""
    try:
        return len((Path(bundle) / "index.md").read_text(encoding="utf-8").splitlines())
    except OSError:
        return 0


def read_index_for_context(bundle: Path, limit: int = INDEX_INJECT_LINES) -> tuple[str, int]:
    """返回 (注入文本, 实际总行数)：最多取前 limit 行，超出时附「可读取全文」提示。"""
    path = Path(bundle) / "index.md"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return "", 0
    total = len(lines)
    text = "\n".join(lines[:limit])
    if total > limit:
        text += f"\n\n…[索引还有正文（共 {total} 行），可用 read_file 读取 {path} 全文，或用 recall 精确查询]…"
    return text, total


def rebuild_index(bundle: Path) -> None:
    """重建 index.md：按 INDEX_GROUPS 分表，entity 组含 user_profile。"""
    bundle = Path(bundle)
    pages = list(iter_pages(bundle))
    lines = ["# Memory 索引", ""]
    for t, label in INDEX_GROUPS:
        wanted = {t}
        if t == "entity":
            wanted.add("user_profile")
        items = [(page_id(p, bundle), fm) for p, fm, _ in pages if fm and normalize_type(fm.get("type")) in wanted]
        lines.append(f"## {label}")
        lines.append("")
        if not items:
            lines.append("（暂无）")
            lines.append("")
            continue
        for pid, fm in sorted(items, key=lambda x: str(x[1].get("title") or "")):
            title = str(fm.get("title") or pid)
            desc = str(fm.get("description") or "")[:80]
            lines.append(f"- [[{pid}]] — {title} · {desc}")
        lines.append("")
    atomic_write(bundle / "index.md", "\n".join(lines).rstrip("\n") + "\n")


# ── 单页校验 ──────────────────────────────────────────────────────────────


def check_page(path: Path, fm: dict[str, Any] | None, text: str, bundle: Path) -> tuple[list[str], list[str]]:
    """校验单页：返回 (errors, warns)。确定性项为 ERROR，启发式为 WARN。"""
    errors: list[str] = []
    warns: list[str] = []
    try:
        rel = Path(path).resolve().relative_to(Path(bundle).resolve()).as_posix()
    except ValueError:
        rel = str(path)

    if fm is None:
        errors.append(f"{rel}: 缺 frontmatter 或 YAML 解析失败")
        return errors, warns

    for f in ("type", "title", "description"):
        if not str(fm.get(f) or "").strip():
            errors.append(f"{rel}: 缺字段 {f}")
    if not isinstance(fm.get("tags"), list) or not fm.get("tags"):
        errors.append(f"{rel}: tags 须为非空列表")

    sources = fm.get("sources")
    if isinstance(sources, dict):
        sources = [sources]
    if not isinstance(sources, list) or not sources:
        errors.append(f"{rel}: sources 须为非空列表")
    else:
        for i, s in enumerate(sources):
            if not isinstance(s, dict) or not str(s.get("resource") or "").strip():
                errors.append(f"{rel}: sources[{i}] 缺 resource")
                continue
            v = str(s["resource"]).strip()
            if is_followable(v):
                p = resolve(v, Path(path).parent, bundle)
                if p is not None and not p.exists():
                    errors.append(f"{rel}: sources[{i}] 指向不存在的文件 {v}")

    gen = fm.get("generated")
    if not isinstance(gen, dict) or not gen.get("by") or not gen.get("at"):
        errors.append(f"{rel}: generated 须含 by/at")
    elif not re.fullmatch(RFC3339_RE, str(gen["at"])):
        errors.append(f"{rel}: generated.at 非 RFC3339: {gen['at']!r}")

    t = normalize_type(fm.get("type"))
    if t not in WIKI_TYPES:
        errors.append(f"{rel}: type 非法 {fm.get('type')!r}")
        return errors, warns
    expected_dir = type_dir(t)
    if Path(path).parent.name != expected_dir:
        errors.append(f"{rel}: type={t} 应在 {expected_dir}/ 目录")

    status = fm.get("status")
    if status and status not in ("draft", "stable", "deprecated"):
        warns.append(f"{rel}: status 非标准值 {status!r}")
    sb = fm.get("superseded_by")
    if sb and is_followable(str(sb).strip()):
        p = resolve(str(sb).strip(), Path(path).parent, bundle)
        if p is not None and not p.exists():
            warns.append(f"{rel}: superseded_by 指向不存在的文件 {sb}")
    if len(str(fm.get("description") or "")) > 120:
        warns.append(f"{rel}: description 超 120 字")
    for pat in SECRET_PATTERNS:
        if pat.search(text):
            errors.append(f"{rel}: 疑似敏感信息（{pat.pattern[:30]}...）")
            break
    return errors, warns


def run_lint(bundle: Path) -> dict[str, Any]:
    """全局体检：单页校验 + index 对账 + 链接断链 + 启发式检查。

    确定性项（schema/断链/孤儿页）为 ERROR，启发式（过期/稀疏/空页）为 WARN。
    不隐式生成 graph.json；只读其 orphans 字段（若存在）。
    """
    bundle = Path(bundle)
    errors: list[str] = []
    warns: list[str] = []
    pages = list(iter_pages(bundle))

    for path, fm, text in pages:
        e, w = check_page(path, fm, text, bundle)
        errors.extend(e)
        warns.extend(w)

    index = bundle / "index.md"
    if not index.exists():
        errors.append("index.md 不存在（先跑 rebuild_index）")
    else:
        count = index_line_count(bundle)
        if count > INDEX_INJECT_LINES:
            warns.append(f"index.md 超过 {INDEX_INJECT_LINES} 行（当前 {count} 行），请合并同类条目或缩短描述")
    linked: set[str] = set()
    if index.exists():
        for v, kind in extract_links(index.read_text(encoding="utf-8")):
            if kind == "wiki":
                linked.add(v.split("#")[0].strip().removesuffix(".md"))
                continue
            if v.startswith(("http://", "https://", "#", "mailto:")):
                continue
            p = resolve(v, index.parent, bundle)
            if p is None:
                continue
            if not p.exists():
                errors.append(f"index.md: 断链 {v}")
                continue
            rel = p.relative_to(bundle).as_posix()
            linked.add(rel)
            linked.add(page_id(p, bundle))

    page_ids = {page_id(p, bundle) for p, _fm, _t in pages}
    for path, fm, text in pages:
        rel = path.relative_to(bundle).as_posix()
        pid = page_id(path, bundle)
        if rel not in linked and pid not in linked and pid.split("/")[-1] not in linked:
            errors.append(f"{rel}: 孤儿页（未收录 index）")
        for v, kind in extract_links(text):
            if kind == "wiki":
                target = v.split("#")[0].strip().removesuffix(".md")
                if target and target not in page_ids and target not in {x.split("/")[-1] for x in page_ids}:
                    errors.append(f"{rel}: 断链 [[{v}]]")
                continue
            if v.startswith(("http://", "https://", "#", "mailto:")):
                continue
            p = resolve(v, path.parent, bundle)
            if p is not None and not p.exists():
                errors.append(f"{rel}: 断链 {v}")

    today = date.today().isoformat()
    for path, fm, text in pages:
        pid = page_id(path, bundle)
        stale = str((fm or {}).get("stale_after") or "")
        if stale and today > stale:
            warns.append(f"{pid}: 已过期（stale_after {stale}）")
        body = split_frontmatter(text)[1]
        if len(body.strip()) < 10:
            warns.append(f"{pid}: 空页（正文 < 10 字）")
        if len(extract_links(text)) < 2:
            warns.append(f"{pid}: 稀疏页（正文链接 < 2）")

    return {
        "summary": {"total_pages": len(pages), "errors": len(errors), "warns": len(warns)},
        "errors": errors,
        "warns": warns,
        "healthy": not errors,
    }


def query_pages(
    bundle: Path, question: str, top_k: int = 5, min_trust: str = "unverified"
) -> list[tuple[str, str, str]]:
    """轻量查询：按 question 中的词在页面标题/描述/标签上打分，返回 top_k 个 (id, title, 摘要)。

    不做 embedding；按词命中计数 + 标签加权，足够小规模 wiki 使用。
    低于 min_trust 的页面不参与召回（信任分级按 frontmatter 的 verified[] 计算）。
    """
    words = [w for w in re.split(r"\s+", str(question).strip()) if w]
    if not words:
        return []
    threshold = _TRUST_ORDER.index(min_trust) if min_trust in _TRUST_ORDER else 0
    scored: list[tuple[int, str, str, str]] = []
    for path, fm, _text in iter_pages(bundle):
        if not fm:
            continue
        if _TRUST_ORDER.index(trust_tier_of(fm)) < threshold:
            continue
        title = str(fm.get("title") or "")
        desc = str(fm.get("description") or "")
        tags = " ".join(str(t) for t in (fm.get("tags") or []))
        blob = f"{title} {desc} {tags}"
        score = sum(blob.lower().count(w.lower()) for w in words)
        if score > 0:
            scored.append((score, page_id(path, bundle), title, desc[:80]))
    scored.sort(key=lambda x: -x[0])
    return [(pid, title, desc) for _s, pid, title, desc in scored[: max(0, top_k)]]


def format_query(bundle: Path, question: str, top_k: int = 5, min_trust: str = "unverified") -> str:
    """把查询结果格式化为带引用的文本，供 wiki_query 工具返回。"""
    hits = query_pages(bundle, question, top_k, min_trust)
    if not hits:
        return "wiki 中未找到相关内容。"
    lines = [f"命中 {len(hits)} 页："]
    lines += [f"- [[{pid}]] {title} · {desc}" for pid, title, desc in hits]
    return "\n".join(lines)


# ── Skills：扁平化 skill 条目的读取、按需加载与调用日志 ──────────────────


def list_skills(bundle: Path) -> list[tuple[str, str]]:
    """列出可用 skill：(id, description)。供 recall/内部使用；广告由 rebuild_index 写进 index.md。"""
    skills: list[tuple[str, str]] = []
    root = Path(bundle) / "skills"
    if not root.is_dir():
        return skills
    for path in sorted(root.glob("*.md")):
        try:
            fm = parse_frontmatter(path.read_text(encoding="utf-8"))
        except OSError:  # pragma: no cover - 读取失败跳过
            continue
        if fm and normalize_type(fm.get("type")) == "skill":
            desc = str(fm.get("description") or "").strip()
            if desc:
                skills.append((path.stem, desc))
    return skills


def _skill_resources(bundle: Path, skill_id: str, limit: int = 10) -> list[str]:
    """收集与该 skill 相关的资源路径（文件名以 <id> 前缀或后缀匹配），最多 limit 个。"""
    found: list[str] = []
    for kind in SKILL_RESOURCE_DIRS:
        root = Path(bundle) / "skills" / kind
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            if path.is_file() and (path.stem.startswith(skill_id) or skill_id in path.stem):
                found.append(path.relative_to(bundle).as_posix())
    return found[:limit]


def load_skill(bundle: Path, skill_id: str, min_trust: str = "unverified") -> tuple[str, list[str]] | None:
    """按需加载 skill：返回 (去 frontmatter 的正文, 相关资源路径)；不合法/不存在/信任不足返回 None。"""
    if not skill_id or not SKILL_ID_RE.fullmatch(skill_id):
        return None
    path = Path(bundle) / "skills" / f"{skill_id}.md"  # kebab-case 校验挡住 .. 与绝对路径
    try:
        fm, body = split_frontmatter(path.read_text(encoding="utf-8"))
    except OSError:  # pragma: no cover - 文件不可读
        return None
    if not fm or normalize_type(fm.get("type")) != "skill":
        return None
    if _TRUST_ORDER.index(trust_tier_of(fm)) < (_TRUST_ORDER.index(min_trust) if min_trust in _TRUST_ORDER else 0):
        return None
    if any(pat.search(body) for pat in SECRET_PATTERNS):
        return None
    return body.strip(), _skill_resources(bundle, skill_id)


def log_skill_usage(state_dir: Path, skill_id: str, *, ok: bool, reason: str = "") -> None:
    """把一次 use_skill 调用追加到 <state_dir>/skills-usage.jsonl（append-only，供统计分析）。"""
    record = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "skill": skill_id,
        "ok": ok,
        "reason": reason,
    }
    path = Path(state_dir) / SKILL_USAGE_LOG
    try:
        with _WRITE_LOCK:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            path.chmod(0o600)
    except OSError as exc:  # pragma: no cover - 日志失败不影响使用
        logger.warning(f"skill 调用日志写入失败：{type(exc).__name__}: {exc}")


# ── 关系图（第一阶段实施） ────────────────────────────────────────────────


def build_graph(bundle: Path) -> dict[str, Any]:
    """构建知识图谱 dict 并原子写入 graph.json。

    节点：concept（真实页面）/ asset（引用文件）/ missing（断链目标）。
    边：link / sources / superseded_by 确定性边 + inferred COMPLEMENT（共享 tag，confidence 下调）。
    丢弃：success/failure → CONTRADICT、vis.js HTML、类型颜色表。
    """
    bundle = Path(bundle)
    nodes: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, Any]] = []
    seen_edges: set[tuple[str, str, str, str]] = set()
    pages: list[tuple[str, dict[str, Any], str]] = []

    def add_node(nid: str, **kw: Any) -> None:
        if nid not in nodes:
            nodes[nid] = {"id": nid, **kw}

    def add_edge(src: str, dst: str, kind: str, label: str = "") -> None:
        if src == dst:
            return
        key = (src, dst, kind, label)
        if key in seen_edges:
            return
        seen_edges.add(key)
        e: dict[str, Any] = {"source": src, "target": dst, "kind": kind}
        if label:
            e["label"] = label
        edges.append(e)

    for path, fm, text in iter_pages(bundle):
        fm = fm or {}
        pid = page_id(path, bundle)
        pages.append((pid, fm, text))
        node: dict[str, Any] = {
            "kind": "concept",
            "type": normalize_type(fm.get("type")),
            "title": str(fm.get("title") or ""),
            "description": str(fm.get("description") or "")[:120],
            "tags": fm.get("tags") or [],
            "path": path.relative_to(bundle).as_posix(),
            "trust": trust_tier_of(fm),
        }
        add_node(pid, **node)

    concept_ids = set(nodes)
    stem_to_id: dict[str, str] = {}
    for cid in concept_ids:
        stem_to_id[cid] = cid
        stem_to_id[cid.split("/")[-1]] = cid

    def follow(src: str, val: Any, kind: str, base: Path) -> None:
        v = str(val).strip().split("#", 1)[0]
        if not v or not is_followable(v):
            return
        p = resolve(v, base, bundle)
        if p is None:
            return
        rel = p.relative_to(bundle).as_posix()
        if not p.exists():
            add_node(rel, kind="missing", title=v)
            add_edge(src, rel, kind)
            return
        if page_id(p, bundle) in concept_ids:
            add_edge(src, page_id(p, bundle), kind)
            return
        add_node(rel, kind="asset", title=p.name, path=rel)
        add_edge(src, rel, kind)

    for pid, fm, text in pages:
        base = (bundle / nodes[pid]["path"]).parent
        for v, kind in extract_links(text):
            if kind == "wiki":
                target = v.split("#")[0].strip().removesuffix(".md")
                resolved = stem_to_id.get(target)
                if resolved:
                    add_edge(pid, resolved, "link", "wikilink")
                elif target:
                    add_node(target, kind="missing", title=v)
                    add_edge(pid, target, "link", "wikilink")
                continue
            if v.startswith(("http://", "https://", "#", "mailto:")):
                continue
            follow(pid, v, "link", base)
        sources = fm.get("sources") or []
        if isinstance(sources, dict):
            sources = [sources]
        for s in sources:
            if isinstance(s, dict) and s.get("resource"):
                follow(pid, s["resource"], "sources", base)
        if fm.get("superseded_by"):
            follow(pid, fm["superseded_by"], "superseded_by", base)

    # 推断边：共享 tag → COMPLEMENT（confidence 下调至 0.5，仅同类型页面对）
    tag_to_ids: dict[str, list[str]] = {}
    for pid, fm, _text in pages:
        for tag in fm.get("tags") or []:
            tag_to_ids.setdefault(str(tag), []).append(pid)
    inferred_seen: set[tuple[str, str]] = set()
    for ids in tag_to_ids.values():
        for i, a in enumerate(ids):
            for b in ids[i + 1 :]:
                pair = tuple(sorted((a, b)))
                if pair in inferred_seen:
                    continue
                inferred_seen.add(pair)
                edges.append(
                    {
                        "source": pair[0],
                        "target": pair[1],
                        "kind": "inferred",
                        "label": "COMPLEMENT",
                        "confidence": 0.5,
                    }
                )

    linked_ids = {e["source"] for e in edges} | {e["target"] for e in edges}
    graph: dict[str, Any] = {
        "okf_version": "0.3",
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "nodes": list(nodes.values()),
        "edges": edges,
        "stats": {
            "concepts": sum(1 for n in nodes.values() if n["kind"] == "concept"),
            "assets": sum(1 for n in nodes.values() if n["kind"] == "asset"),
            "missing": sum(1 for n in nodes.values() if n["kind"] == "missing"),
            "edges": len(edges),
            "inferred_edges": sum(1 for e in edges if e["kind"] == "inferred"),
            "orphans": sum(1 for pid, _fm, _t in pages if pid not in linked_ids),
        },
    }
    with _WRITE_LOCK:
        atomic_write(bundle / "graph.json", json.dumps(graph, ensure_ascii=False, indent=2) + "\n")
    return graph

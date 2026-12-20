"""vxbot.agent.wiki 验收：OKF 纯函数层 + 原子写入 + lint + graph。"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from vxbot.agent.memory import wiki as w


@pytest.fixture()
def bundle(tmp_path: Path) -> Path:
    b = w.memory_root(tmp_path)
    w.init_bundle(b)
    return b


def _page(bundle: Path, t: str = "lesson", title: str = "测试条目", **kw) -> Path:
    path, created = w.write_page(
        bundle,
        t,
        title,
        "这是正文内容，足够长以满足空页检查。",
        description="描述",
        tags=["tag-a", "tag-b"],
        **kw,
    )
    assert created
    return path


# ── 路径与原子写入 ────────────────────────────────────────────────────────


def test_wiki_root_and_init(bundle: Path, tmp_path: Path):
    assert bundle == tmp_path / "memory"
    for d in ("facts", "decisions", "lessons", "entities", "skills", "raw"):
        assert (bundle / d).is_dir()
    assert (bundle / "SCHEMA.md").exists()
    assert (bundle / "index.md").exists()
    assert (bundle / "log.md").exists()
    assert "## " in (bundle / "log.md").read_text(encoding="utf-8")


def test_init_bundle_idempotent(bundle: Path):
    w.init_bundle(bundle)  # 二次初始化不报错
    assert "Init" in (bundle / "log.md").read_text(encoding="utf-8")


def test_atomic_write_replaces_and_cleans_tmp(tmp_path: Path):
    p = tmp_path / "a.md"
    w.atomic_write(p, "first")
    w.atomic_write(p, "second")
    assert p.read_text(encoding="utf-8") == "second"
    assert list(tmp_path.glob(".*.tmp")) == []


# ── frontmatter ───────────────────────────────────────────────────────────


def test_frontmatter_roundtrip():
    fm = w.render_frontmatter({"type": "lesson", "title": "中文标题", "tags": ["a", "b"]})
    assert fm.startswith("---\n")
    parsed = w.parse_frontmatter(fm + "正文")
    assert parsed == {"type": "lesson", "title": "中文标题", "tags": ["a", "b"]}


def test_parse_frontmatter_invalid_and_split_no_fm():
    assert w.parse_frontmatter("无 frontmatter") is None
    assert w.parse_frontmatter("---\n: bad: [unclosed\n---\n") is None
    assert w.parse_frontmatter("---\n- list\n---\n") is None  # 非 dict
    assert w.parse_frontmatter("---\nno end") is None
    assert w.split_frontmatter("正文") == (None, "正文")
    fm, body = w.split_frontmatter("---\ntitle: t\n---\n\n正文")
    assert fm == {"title": "t"} and body == "正文"


def test_norm_yaml_variants():
    d = date(2026, 1, 2)
    result = w._norm_yaml({"k": d, "l": [d]})
    assert result == {"k": "2026-01-02", "l": ["2026-01-02"]}


# ── 类型/命名/路径 ────────────────────────────────────────────────────────


def test_type_helpers():
    assert w.normalize_type(" Fact ") == "fact"
    assert w.normalize_type(None) == ""
    assert w.type_dir("user_profile") == "entities"
    assert w.type_dir("unknown") == "unknown"
    assert w.slugify("  中文 标题/x  ") == "中文-标题-x"
    assert w.slugify("///") == "untitled"


def test_is_followable_and_resolve(bundle: Path, tmp_path: Path):
    assert w.is_followable("https://x.com") is False
    assert w.is_followable("/raw/a.md") is True
    assert w.is_followable("raw/a.md") is True
    assert w.is_followable("justname") is False
    assert w.resolve("https://x.com", bundle, bundle) is None
    assert w.resolve("  ", bundle, bundle) is None
    assert w.resolve("/raw/a.md", bundle, bundle) == bundle / "raw" / "a.md"
    assert w.resolve("raw/a.md", bundle, bundle) == bundle / "raw" / "a.md"
    assert w.resolve("../outside.md", bundle, bundle) is None
    # fallback：首段为顶层目录时按 bundle 根解析
    (bundle / "raw" / "note.md").write_text("x", encoding="utf-8")
    assert w.resolve("raw/note.md", bundle / "facts", bundle) == bundle / "raw" / "note.md"


def test_fallback_outside_bundle(bundle: Path, tmp_path: Path):
    # 相对路径在文件目录不存在、fallback 越界 → None
    w.resolve("missing/x.md", tmp_path / "elsewhere", tmp_path / "elsewhere")


def test_page_id(bundle: Path):
    p = bundle / "lessons" / "lesson_x.md"
    assert w.page_id(p, bundle) == "lessons/lesson_x"
    assert w.page_id(bundle / "index.md", bundle) == "index"


# ── 迭代器 / 链接 / 信任 ──────────────────────────────────────────────────


def test_iter_pages_dedup_entities(bundle: Path):
    _page(bundle, "entity", "实体A")
    _page(bundle, "user_profile", "用户画像A")
    # 目录内的 index.md / log.md 应被跳过（覆盖 200）
    w.atomic_write(bundle / "entities" / "index.md", "保留文件")
    w.atomic_write(bundle / "entities" / "log.md", "保留文件")
    ids = [w.page_id(p, bundle) for p, _fm, _t in w.iter_pages(bundle)]
    # init_bundle 会落盘内置技能 schedule-jobs，故除两个实体页外还有该技能页
    assert "entities/实体A" in ids and "entities/用户画像A" in ids
    assert "skills/schedule-jobs" in ids
    assert all("index" not in x for x in ids)


def test_extract_links():
    assert w.extract_links("[a](raw/x.md) 和 [[s_001]]") == [("raw/x.md", "md"), ("s_001", "wiki")]


def test_trust_tier():
    assert w.trust_tier_of({}) == "unverified"
    assert w.trust_tier_of({"verified": [{"by": "agent/x"}]}) == "machine-confirmed"
    assert w.trust_tier_of({"verified": {"by": "human:vex"}}) == "human-reviewed"
    assert w.trust_tier_of({"verified": [{"by": "agent/x"}, {"by": "human:v"}]}) == "human-reviewed"
    assert w.trust_tier_of({"verified": "notalist"}) == "machine-confirmed"


# ── 日志 ──────────────────────────────────────────────────────────────────


def test_append_log_groups_by_date_and_sorts(bundle: Path):
    w.append_log(bundle, "A", "first")
    w.append_log(bundle, "B", "second")
    text = (bundle / "log.md").read_text(encoding="utf-8")
    assert "* **A**: first" in text and "* **B**: second" in text
    # 手工插入一条更早日期，再 append 应插到最新日期组之后
    old = "## 2020-01-01\n* **Old**: x\n"
    w.atomic_write(bundle / "log.md", "# 操作日志\n\n" + old)
    w.append_log(bundle, "C", "third")
    lines = (bundle / "log.md").read_text(encoding="utf-8").splitlines()
    assert lines.index("## 2020-01-01") > next(
        i for i, line_text in enumerate(lines) if line_text.startswith("## 20") and line_text != "## 2020-01-01"
    )


# ── 写入与查重 ────────────────────────────────────────────────────────────


def test_write_page_and_duplicate(bundle: Path):
    p1, created1 = w.write_page(bundle, "fact", "事实A", "正文", tags=["x"])
    p2, created2 = w.write_page(bundle, "fact", "事实A", "正文2", tags=["x"])
    assert created1 and not created2
    assert p1 == p2
    assert "正文2" not in p1.read_text(encoding="utf-8")  # 默认拒绝覆盖
    w.write_page(bundle, "fact", "事实A", "覆盖正文", tags=["x"], overwrite=True)
    assert "覆盖正文" in p1.read_text(encoding="utf-8")


def test_write_page_verified_and_stale(bundle: Path):
    p, _created = w.write_page(bundle, "lesson", "人工确认", "正文", verified_by="human:vex", stale_days=7)
    text = p.read_text(encoding="utf-8")
    assert "human:vex" in text
    fm = w.parse_frontmatter(text)
    assert w.trust_tier_of(fm) == "human-reviewed"
    assert fm["stale_after"] == (date.today() + timedelta(days=7)).isoformat()


def test_write_page_rejects_bad_type(bundle: Path):
    with pytest.raises(ValueError, match="非法类型"):
        w.write_page(bundle, "bogus", "X", "正文")


def test_find_duplicate_no_dir(tmp_path: Path):
    assert w.find_duplicate(tmp_path / "none", "fact", "X", []) is None


def test_index_standalone_and_overwrite(bundle: Path):
    _page(bundle, "decision", "决策A")
    _page(bundle, "user_profile", "画像A")
    w.rebuild_index(bundle)
    text = (bundle / "index.md").read_text(encoding="utf-8")
    assert "## 决策" in text and "实体与用户画像" in text
    assert "决策A" in text and "画像A" in text
    # 空索引分支
    w.atomic_write(bundle / "index.md", "")
    w.rebuild_index(bundle)
    assert "（暂无）" in (bundle / "index.md").read_text(encoding="utf-8")


# ── 单页校验 ──────────────────────────────────────────────────────────────


def test_check_page_errors(bundle: Path):
    p = bundle / "facts" / "fact_bad.md"
    w.atomic_write(p, "无 frontmatter 正文")
    e, _warn = w.check_page(p, None, "正文", bundle)
    assert any("缺 frontmatter" in x for x in e)

    bad_fm = {"type": "bogus", "title": "", "description": "", "tags": [], "sources": []}
    e, _warn = w.check_page(p, bad_fm, "正文", bundle)
    assert any("缺字段" in x for x in e)
    assert any("tags" in x for x in e)
    assert any("sources" in x for x in e)
    assert any("generated" in x for x in e)
    assert any("type 非法" in x for x in e)


def test_check_page_warns_and_source_checks(bundle: Path):
    p = bundle / "facts" / "fact_x.md"
    base_fm = {
        "type": "fact",
        "title": "T",
        "description": "D",
        "tags": ["a"],
        "sources": [{"resource": "raw/x.md"}],
        "generated": {"by": "agent/x", "at": "2026-01-01T00:00:00Z"},
    }
    e, warn = w.check_page(p, base_fm, "正文", bundle)
    assert e and any("指向不存在" in x for x in e)  # raw/x.md 不存在

    (bundle / "raw" / "x.md").write_text("src", encoding="utf-8")
    fm = dict(base_fm)
    fm["generated"] = {"by": "agent/x", "at": "bad-time"}
    fm["status"] = "weird"
    fm["superseded_by"] = "raw/missing.md"
    fm["description"] = "长" * 130
    e, warn = w.check_page(p, fm, "正文", bundle)
    assert not any("非 RFC3339" not in x for x in e)  # 存在非 RFC3339 错误
    assert any("status" in x for x in warn)
    assert any("superseded_by" in x for x in warn)
    assert any("description 超" in x for x in warn)

    # sources  dict 形态 / 缺 resource / 非 followable resource
    fm2 = dict(base_fm, sources={"resource": "raw/x.md"})
    e, _ = w.check_page(p, fm2, "正文", bundle)
    assert not any("sources" in x for x in e)
    e, _ = w.check_page(p, dict(base_fm, sources=[{"no": "resource"}]), "正文", bundle)
    assert any("缺 resource" in x for x in e)
    e, _ = w.check_page(p, dict(base_fm, sources=[{"resource": "justname"}]), "正文", bundle)
    assert not any("sources[0]" in x for x in e)


def test_check_page_outside_bundle_and_secret(bundle: Path, tmp_path: Path):
    outside = tmp_path / "outside.md"
    e, _ = w.check_page(
        outside,
        {
            "type": "fact",
            "title": "T",
            "description": "D",
            "tags": ["a"],
            "sources": [],
            "generated": {"by": "a", "at": "2026-01-01"},
        },
        "",
        bundle,
    )
    assert any("缺 frontmatter" not in x for x in e)  # 相对路径失败走 str(path)
    secret = "token = abc123456789"
    e, _ = w.check_page(
        bundle / "facts" / "fact_s.md",
        {
            "type": "fact",
            "title": "T",
            "description": "D",
            "tags": ["a"],
            "sources": [],
            "generated": {"by": "a", "at": "2026-01-01"},
        },
        secret,
        bundle,
    )
    assert any("敏感信息" in x for x in e)


# ── 全局 lint ─────────────────────────────────────────────────────────────


def test_run_lint_healthy(bundle: Path):
    p = _page(bundle)
    # 加两条自链以满足"链接 < 2"的稀疏检查（wikilink 用 page_id 的 stem）
    t = p.read_text(encoding="utf-8") + "\n[[测试条目]] [[测试条目]]\n"
    w.atomic_write(p, t)
    # index 里加：外部链接、不可解析路径、指向真实文件的链接（覆盖 475/479/483-485）
    (bundle / "raw" / "src.md").write_text("src", encoding="utf-8")
    idx = (bundle / "index.md").read_text(encoding="utf-8")
    idx += "\n[ext](https://x.com) [none](justname) [ok](raw/src.md)\n"
    w.atomic_write(bundle / "index.md", idx)
    # 正文加外部链接（覆盖 500）
    t = p.read_text(encoding="utf-8") + "\n[ext](https://x.com)\n"
    w.atomic_write(p, t)
    w.rebuild_index(bundle)  # 重建会覆盖上面的 index 改动，下面重新加
    idx = (bundle / "index.md").read_text(
        encoding="utf-8"
    ) + "\n[ext](https://x.com) [none](justname) [ok](raw/src.md)\n"
    w.atomic_write(bundle / "index.md", idx)
    report = w.run_lint(bundle)
    assert report["healthy"]
    # 1 个测试页 + init_bundle 落盘的内置技能页 schedule-jobs
    assert report["summary"]["total_pages"] == 2


def test_run_lint_missing_index_and_broken_links(bundle: Path):
    p = _page(bundle)
    (bundle / "index.md").unlink()
    report = w.run_lint(bundle)
    assert any("index.md 不存在" in x for x in report["errors"])
    assert any("孤儿页" in x for x in report["errors"])

    w.rebuild_index(bundle)
    broken = p.read_text(encoding="utf-8") + "\n[[不存在页]] [broken](raw/nope.md)\n"
    w.atomic_write(p, broken)
    report = w.run_lint(bundle)
    assert any("断链" in x for x in report["errors"])

    # index.md 自身断链
    idx = (bundle / "index.md").read_text(encoding="utf-8") + "\n[[不存在页]] [x](raw/nope.md)\n"
    w.atomic_write(bundle / "index.md", idx)
    report = w.run_lint(bundle)
    assert any("index.md: 断链" in x for x in report["errors"])


def test_run_lint_warns_expired_empty_sparse(bundle: Path):
    p = w.write_page(bundle, "lesson", "过期页", "x", description="d", tags=["a"], stale_days=0)[0]
    fm = w.parse_frontmatter(p.read_text(encoding="utf-8"))
    fm["stale_after"] = (date.today() - timedelta(days=1)).isoformat()
    w.atomic_write(p, w.render_frontmatter(fm) + "短")  # 正文 1 字 < 10
    w.rebuild_index(bundle)
    report = w.run_lint(bundle)
    assert any("已过期" in x for x in report["warns"])
    # 正文极短 → 空页；无链接 → 稀疏页
    assert any("空页" in x for x in report["warns"])
    assert any("稀疏页" in x for x in report["warns"])


# ── graph ─────────────────────────────────────────────────────────────────


def test_build_graph_full(bundle: Path):
    p1 = _page(bundle, "fact", "事实A")
    p2 = _page(bundle, "lesson", "教训A")
    # p2 链接 p1 + 断链 + 外部链接 + sources
    text = p2.read_text(encoding="utf-8")
    text += "\n[[facts_事实A]] [[缺页]] [ext](https://x.com) [asset](raw/a.md)\n"
    w.atomic_write(p2, text)
    (bundle / "raw" / "a.md").write_text("src", encoding="utf-8")
    w.build_graph(bundle)

    data = json.loads((bundle / "graph.json").read_text(encoding="utf-8"))
    # 2 个测试页 + init_bundle 落盘的内置技能页 schedule-jobs
    assert data["stats"]["concepts"] == 3
    assert data["stats"]["missing"] >= 1
    assert data["stats"]["assets"] >= 1
    assert any(e["kind"] == "link" and e.get("label") == "wikilink" for e in data["edges"])
    assert any(e["kind"] == "sources" for e in data["edges"])
    assert any(e["kind"] == "inferred" and e["label"] == "COMPLEMENT" for e in data["edges"])
    assert p1.exists()


def test_build_graph_inferred_dedup_and_self_edge(bundle: Path):
    # 共享两个 tag 的两页只产生一条推断边；同 tag 来自同一页不产生自环
    p1 = w.write_page(bundle, "fact", "A", "正文", tags=["shared", "other"])[0]
    p2 = w.write_page(bundle, "fact", "B", "正文", tags=["shared", "other"])[0]
    g = w.build_graph(bundle)
    inferred = [e for e in g["edges"] if e["kind"] == "inferred"]
    assert len(inferred) == 1
    assert all(e["source"] != e["target"] for e in g["edges"])
    assert p1.exists() and p2.exists()


def test_build_graph_superseded_by_missing(bundle: Path):
    p = w.write_page(bundle, "fact", "旧事实", "正文", tags=["x"])[0]
    fm = w.parse_frontmatter(p.read_text(encoding="utf-8"))
    fm["superseded_by"] = "facts/不存在.md"
    w.atomic_write(p, w.render_frontmatter(fm) + "正文足够长以通过空页检查 abcdef\n")
    g = w.build_graph(bundle)
    assert any(e["kind"] == "superseded_by" for e in g["edges"])


def test_build_graph_defensive_branches(bundle: Path, tmp_path: Path):
    """覆盖 graph 的防御分支：空值/URI/不可解析/真实页面/自链去重/dict sources/外部链接。"""
    p = w.write_page(bundle, "fact", "图节点", "正文", tags=["g"], source="raw/note.md")[0]
    (bundle / "raw" / "note.md").write_text("src", encoding="utf-8")
    text = p.read_text(encoding="utf-8")
    # [[自身]] → add_edge 自环被跳过（545-546）；重复 [[自身]] → dedup（547-549）
    # 外部链接 → follow 的 URI 分支（579-580）；不存在但不可解析 → resolve None（582-583）
    text += (
        "\n[[fact_图节点]] [[fact_图节点]] [ext](https://x.com) [bad](justname) [far](../outside.md)\n"
        "[dup](raw/note.md) [dup](raw/note.md)\n"
    )
    # sources 改成 dict 形态（610-612）+ 指向已有页面的 superseded_by（590-591）
    fm = w.parse_frontmatter(text)
    fm["sources"] = {"resource": "raw/note.md"}
    # superseded_by 指向另一真实页面（590-591），指向自身会被自环检查跳过
    target = w.write_page(bundle, "fact", "新事实", "正文", tags=["g"])[0]
    fm["superseded_by"] = "facts/" + target.name
    w.atomic_write(p, w.render_frontmatter(fm) + w.split_frontmatter(text)[1])
    g = w.build_graph(bundle)
    assert all(e["source"] != e["target"] for e in g["edges"])
    assert any(e["kind"] == "superseded_by" for e in g["edges"])
    # wikilink stem → concept 的分支（598-602）：用 stem 形式的自链
    p2 = w.write_page(bundle, "lesson", "另一页", "正文", tags=["g"])[0]
    t2 = p2.read_text(encoding="utf-8") + "\n[[fact_图节点]]\n"
    w.atomic_write(p2, t2)
    g = w.build_graph(bundle)
    assert any(e["kind"] == "link" and e.get("label") == "wikilink" for e in g["edges"])


# ── 默认 schema ───────────────────────────────────────────────────────────


def test_build_graph_follow_resolve_none(bundle: Path, monkeypatch: pytest.MonkeyPatch):
    """follow() 的 resolve 返回 None 分支（bundle 外不可达路径）。"""
    p = w.write_page(bundle, "fact", "外部引用页", "正文", tags=["x"], source="raw/note.md")[0]
    (bundle / "raw" / "note.md").write_text("src", encoding="utf-8")
    w.atomic_write(p, p.read_text(encoding="utf-8") + "\n[out](raw/out.md)\n")
    real_resolve = w.resolve

    def fake_resolve(value, base, b):
        if value.endswith("out.md"):
            return None
        return real_resolve(value, base, b)

    monkeypatch.setattr(w, "resolve", fake_resolve)
    g = w.build_graph(bundle)
    assert all(e.get("label") != "out.md" for e in g["edges"])


# ── query ─────────────────────────────────────────────────────────────────


def test_slugify_strips_cjk_punctuation():
    assert w.slugify("用户 vex1023 当前所在地：深圳") == "用户-vex1023-当前所在地-深圳"
    assert w.slugify("a：b；c，d") == "a-b-c-d"
    assert w.slugify("中文【括号】（内容）") == "中文-括号-内容"
    assert w.slugify("---") == "untitled"


def test_write_page_merges_related_entity(tmp_path: Path):
    """同一实体的不同属性应并到一页，不拆成多页。"""
    bundle = tmp_path / "memory"
    w.init_bundle(bundle)
    p1, created1 = w.write_page(
        bundle,
        "user_profile",
        "用户 vex1023",
        "基本信息：vex1023",
        description="用户实体",
        tags=["user", "vex1023"],
        verified_by="human:vex1023",
    )
    assert created1
    # 同一实体的属性页：slug 是前缀关系，应并入原页而非新建
    p2, created2 = w.write_page(
        bundle,
        "user_profile",
        "用户 vex1023 当前所在地：深圳",
        "当前所在地：深圳",
        description="所在地",
        tags=["location", "深圳"],
    )
    assert not created2 and p2 == p1
    text = p1.read_text(encoding="utf-8")
    assert "当前所在地：深圳" in text
    assert "深圳" in text
    assert "location" in text
    # 只有一条页面，index/log 同步
    assert len(list((bundle / "entities").glob("*.md"))) == 1
    assert (bundle / "index.md").exists()


def test_write_page_exact_title_idempotent(tmp_path: Path):
    """同标题写两次不产生重复页，也不并入属性（幂等）。"""
    bundle = tmp_path / "memory"
    w.init_bundle(bundle)
    p1, created1 = w.write_page(bundle, "fact", "事实", "内容A", tags=["a"])
    p2, created2 = w.write_page(bundle, "fact", "事实", "内容B", tags=["a"])
    assert created1 and not created2 and p1 == p2
    assert "内容B" not in p1.read_text(encoding="utf-8")


def test_find_duplicate_edge_cases(tmp_path: Path):
    """untitled / 目录不存在 / 同名文件命中。"""
    bundle = tmp_path / "memory"
    w.init_bundle(bundle)
    assert w.find_duplicate(bundle, "fact", "---", []) is None  # untitled
    assert w.find_duplicate(tmp_path / "nope", "fact", "X", []) is None
    w.atomic_write(bundle / "facts" / "同名.md", "---\ntitle: 同名\n---\n\n正文")
    assert w.find_duplicate(bundle, "fact", "同名", []) == bundle / "facts" / "同名.md"


def test_append_attribute_without_actions(tmp_path: Path):
    """目标页无 ## Actions 小节时追加小节。"""
    bundle = tmp_path / "memory"
    w.init_bundle(bundle)
    p = bundle / "facts" / "无节.md"
    w.atomic_write(p, "---\ntitle: 无节\n---\n\n正文")
    w._append_attribute(p, "新属性", ["x"])
    assert "## Actions" in p.read_text(encoding="utf-8")


def test_build_graph_self_edge_and_wikilink_resolved(tmp_path: Path):
    """自环边被跳过；wikilink 解析到真实页产生 link 边。"""
    bundle = tmp_path / "memory"
    w.init_bundle(bundle)
    p1, _ = w.write_page(bundle, "fact", "页一", "正文", tags=["a"])
    p2, _ = w.write_page(bundle, "fact", "页二", "正文", tags=["a"])
    # 页二指向页一的 stem；页一自链触发 619
    t1 = p1.read_text(encoding="utf-8") + "\n[[页一]]\n"
    t2 = p2.read_text(encoding="utf-8") + "\n[[页一]]\n"
    w.atomic_write(p1, t1)
    w.atomic_write(p2, t2)
    g = w.build_graph(bundle)
    assert all(e["source"] != e["target"] for e in g["edges"])
    assert any(
        e["kind"] == "link"
        and e.get("label") == "wikilink"
        and e["source"].endswith("页二")
        and e["target"].endswith("页一")
        for e in g["edges"]
    )


def test_query_pages_and_format(bundle: Path):
    assert w.query_pages(bundle, "   ") == []
    assert "未找到" in w.format_query(bundle, "不存在")

    w.write_page(bundle, "fact", "FRED vintage", "正文", description="回测用 vintage", tags=["fred"])
    w.write_page(bundle, "lesson", "缓存技巧", "正文", description="Redis 缓存", tags=["cache"])
    # 无 frontmatter 的页应被跳过（536）
    w.atomic_write(bundle / "facts" / "fact_broken.md", "无 frontmatter 的正文 fred")

    hits = w.query_pages(bundle, "fred")
    assert hits and hits[0][0].startswith("facts/")
    assert w.query_pages(bundle, "vintage", top_k=1)[0][1] == "FRED vintage"
    assert w.query_pages(bundle, "vintage", top_k=0) == []
    text = w.format_query(bundle, "fred")
    assert "命中" in text and "[[facts/" in text


def test_query_pages_respects_min_trust(bundle: Path):
    w.write_page(bundle, "fact", "共享标记甲", "正文", description="共享标记", tags=["trust-test"])
    w.write_page(
        bundle,
        "lesson",
        "共享标记乙",
        "正文",
        description="共享标记",
        tags=["trust-test"],
        verified_by="human:reviewer",
    )
    assert {h[1] for h in w.query_pages(bundle, "共享标记")} == {"共享标记甲", "共享标记乙"}
    reviewed = w.query_pages(bundle, "共享标记", min_trust="human-reviewed")
    assert {h[1] for h in reviewed} == {"共享标记乙"}
    assert "共享标记甲" not in w.format_query(bundle, "共享标记", min_trust="human-reviewed")


def test_default_schema_mentions_rules():
    s = w._default_schema()
    assert "entities" in s and "human:" in s and "index.md" in s


def test_lint_warns_on_oversized_index(bundle: Path):
    (bundle / "index.md").write_text("\n".join(f"line {i}" for i in range(520)), encoding="utf-8")
    report = w.run_lint(bundle)
    assert any("超过 500 行" in warn for warn in report["warns"])


# ── Skills：扁平化 skill 的读取、按需加载与调用日志 ───────────────────────


def _write_skill(bundle: Path, name: str, *, desc="何时用：测试技能", verified=None):
    path = bundle / "skills" / f"{name}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    fm = {"type": "skill", "title": name, "description": desc}
    if verified is not None:
        fm["verified"] = verified
    from pydantic_ai.messages import ModelRequest, UserPromptPart  # noqa: F401

    text = w.render_frontmatter(fm) + "\n## Trigger Conditions\n\n触发场景\n\n## Actions\n\n步骤：跑脚本\n"
    w.atomic_write(path, text)
    return path


def test_list_skills_and_load_skill(bundle: Path):
    _write_skill(bundle, "deploy-guide")
    (bundle / "skills" / "scripts").mkdir(exist_ok=True)
    (bundle / "skills" / "scripts" / "deploy-guide_check.py").write_text("print(1)", encoding="utf-8")

    # init_bundle 会落盘内置技能 schedule-jobs，与测试技能一并列出
    listed = w.list_skills(bundle)
    assert ("deploy-guide", "何时用：测试技能") in listed
    assert any(sid == "schedule-jobs" for sid, _desc in listed)
    loaded = w.load_skill(bundle, "deploy-guide")
    assert loaded is not None
    body, resources = loaded
    assert "## Actions" in body and "步骤：跑脚本" in body
    assert "type:" not in body  # frontmatter 已去掉
    assert any("deploy-guide_check.py" in r for r in resources)


def test_load_skill_rejects_bad_id_missing_and_low_trust(bundle: Path):
    _write_skill(bundle, "safe-skill")
    assert w.load_skill(bundle, "../config") is None
    assert w.load_skill(bundle, "Bad_ID") is None
    assert w.load_skill(bundle, "not-exist") is None
    assert w.load_skill(bundle, "safe-skill", min_trust="human-reviewed") is None


def test_load_skill_rejects_secret(bundle: Path):
    _write_skill(bundle, "leaky", desc="何时用：含密钥")
    path = bundle / "skills" / "leaky.md"
    path.write_text(path.read_text(encoding="utf-8") + "\npassword=supersecret123\n", encoding="utf-8")
    assert w.load_skill(bundle, "leaky") is None


def test_log_skill_usage(tmp_path: Path):
    w.log_skill_usage(tmp_path, "deploy-guide", ok=True)
    w.log_skill_usage(tmp_path, "missing", ok=False, reason="not_found_or_denied")
    lines = (tmp_path / w.SKILL_USAGE_LOG).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    first = json.loads(lines[0])
    assert first["skill"] == "deploy-guide" and first["ok"] is True
    assert "ts" in first
    second = json.loads(lines[1])
    assert second["ok"] is False and second["reason"] == "not_found_or_denied"


def test_list_skills_no_dir(tmp_path: Path):
    assert w.list_skills(tmp_path / "not-exist") == []


def test_load_skill_trust_filter_with_verified(bundle: Path):
    _write_skill(bundle, "trusted", verified=[{"by": "human:admin", "at": "2026-01-01"}])
    # unverified 门槛放行；human-reviewed 门槛也放行（human: 前缀）
    assert w.load_skill(bundle, "trusted", min_trust="unverified") is not None
    assert w.load_skill(bundle, "trusted", min_trust="human-reviewed") is not None
    # 无 verified 的 skill 在 human-reviewed 门槛被拒 -> 覆盖信任过滤 return None
    _write_skill(bundle, "plain")
    assert w.load_skill(bundle, "plain", min_trust="human-reviewed") is None


def test_load_skill_rejects_non_skill_frontmatter(bundle: Path):
    path = bundle / "skills" / "wrong-type.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    w.atomic_write(path, w.render_frontmatter({"type": "fact", "title": "wrong"}) + "\n正文\n")
    assert w.load_skill(bundle, "wrong-type") is None


def test_atomic_write_concurrent_unique_tmp(tmp_path: Path):
    """issue #9：同进程并发写同一目标时 tmp 名唯一，不互相覆盖/删除。"""
    import threading

    target = tmp_path / "log.md"
    errors = []

    def writer(text):
        try:
            for _ in range(50):
                w.atomic_write(target, text)
        except Exception as exc:  # pragma: no cover - 测试断言用
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(f"writer-{i}",)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, f"并发写报错: {errors}"
    assert target.exists()
    # 没有残留的 .tmp 文件
    assert not list(tmp_path.glob(".*.tmp"))

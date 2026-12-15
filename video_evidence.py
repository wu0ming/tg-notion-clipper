"""Select timestamped source evidence without model calls or guessed timeline positions."""
from __future__ import annotations

from dataclasses import dataclass
from difflib import SequenceMatcher
import re
import unicodedata

CLOCK = r"(?<![\d:])(?:\d{1,2}:)?\d{1,3}:[0-5]\d(?![\d:])"
SPAN = re.compile(rf"(?P<start>{CLOCK})(?:\s*(?:[-–—~～至到]|to)\s*(?P<end>{CLOCK}))?", re.I)
NUMBER = r"[一二两三四五六七八九十\d]+"
ORDINAL = re.compile(rf"(?:第\s*{NUMBER}\s*(?:个|种|组|项|套)?\s*(?:动作|步骤|练习|步|式|招|组|项)|(?:动作|步骤|练习|exercise|step)\s*[#第]?\s*{NUMBER}(?!\d))", re.I)
ORDINAL_LIST = re.compile(rf"第\s*{NUMBER}(?:\s*[、,，和与及]\s*第?\s*{NUMBER})+\s*(?:个|种|组)?\s*(?:动作|步骤|练习|步)")
VIDEO_COMMAND = re.compile(r"^/video(?:@\w+)?(?:\s+|$)", re.I)
FRAME = r"(?:截图|截屏|关键帧|图片|screenshots?|keyframes?)"
CLIP = r"(?:短视频|短片|片段|视频剪辑|mp4|clips?)"
GIF = r"(?:动图|gif)"
SHEET = r"(?:动作分解图?|分解图|拆解图|拼图|四宫格|九宫格|contact\s*sheet)"
MEDIA = rf"(?:{SHEET}|{FRAME}|{CLIP}|{GIF})"
NO_MEDIA = re.compile(rf"(?:不要|不用|无需|不需要|不留|不带|不生成|不附)(?:再)?(?:生成|保存|附上|保留|提供)?\s*{MEDIA}(?:\s*[和与及、或+]\s*{MEDIA})*", re.I)
COUNT = re.compile(rf"({NUMBER})\s*(?:个|组|种|项|套)?\s*(?:关键|主要)?(?:动作|练习|步骤|片段)")
POSTURE = re.compile(r"(?:站姿|站立|坐姿|仰卧|俯卧|侧卧|跪姿|宽距|窄距|弓步|单腿|双腿)(?:保持)?[^，。！？]{0,7}(?:勾脚|抬腿|屈膝|伸膝|屈伸|双脚悬空|蹲起|深蹲|提踵|抬髋|划船|推举|平举|屈肘|伸肘|开合|转体|侧屈)")
NON_ACTION = re.compile(r"^(?:片头|片尾|结尾|开场|介绍|简介|目录|前言|总结|引言|热身前|intro|outro|overview)(?:$|[\s:：])", re.I)
SHARE = re.compile(r"【[^】]{1,400}(?:哔哩哔哩|bilibili|YouTube)[^】]*】", re.I)
BOILERPLATE = re.compile(
    r"请帮我|帮我|麻烦|请|只要|只想|只看|我想|我只|需要|想要|关于|有关|涉及|包含|提到|展示|"
    r"这段视频|这个视频|该视频|视频里|视频中|里面|里边|其中|出现|所有的|相关|针对|围绕|关于|跟|把|将|对|的|中|"
    r"做一个|做成|做|帮忙|分别|给我|挑出|整理|记录|归档|保留|找出|找到|提取|保存|标记|截取|"
    r"拆解|关键帧|关键|主要|具体|那些|这些|所有|全部|每个|各个|只|"
    r"动作|练习|步骤|教程|截图|短视频|短片|片段|动图|时间戳|讲解|分步|带上|图文|视频|位置|一段|部分|一下|出来"
)


@dataclass
class Selection:
    steps: list[dict]
    note: str = ""


def clean_instruction(note: str) -> str:
    text = re.sub(r"https?://\S+", " ", SHARE.sub(" ", note or "")).strip()
    text = VIDEO_COMMAND.sub("", unicodedata.normalize("NFKC", text))
    text = re.sub(r"^(?:视频剪藏|剪藏指令|指令)\s*:\s*", "", text)
    text = re.sub(r"(\d{1,3})分([0-5]?\d)秒", lambda m: f"{m[1]}:{int(m[2]):02}", text)
    def second_span(m):
        return "-".join(f"{int(n)//60:02}:{int(n)%60:02}" for n in m.groups())
    return re.sub(r"(?<![\d:])第?(\d{1,4})\s*秒?\s*(?:[-–—~至到]|to)\s*第?(\d{1,4})\s*秒", second_span, text)


def seconds(clock: str) -> int:
    total = 0
    for part in clock.split(":"):
        total = total * 60 + int(part)
    return total


def description_chapters(description: str) -> list[dict]:
    out = []
    for line in description.splitlines()[:500]:
        m = re.match(rf"^\s*[\[(【]?({CLOCK})[\])】]?\s*[-—:：]?\s*(.{{2,150}})$", line)
        if m:
            out.append({"start_sec": seconds(m[1]), "title": m[2].strip()})
    return out


def _compact(text: str) -> str:
    return "".join(re.findall(r"[\w\u4e00-\u9fff]+", unicodedata.normalize("NFKC", text).casefold()))


NEGATION = re.compile(r"不能|不要|避免|并非|不(?:应该|建议|是|能|可)|禁止|切勿|错误(?:示范|做法)")
OPPOSITES = (("内侧", "外侧"), ("内旋", "外旋"), ("向内", "向外"), ("仰卧", "俯卧"),
             ("单脚", "双脚"), ("单腿", "双腿"), ("左腿", "右腿"), ("左脚", "右脚"))


def evidence_conflicts(query: str, text: str) -> bool:
    """Discard explicit opposite direction/posture and caution-only instructions."""
    if NEGATION.search(query) or NEGATION.search(text):
        return True
    for lhs, rhs in OPPOSITES:
        if ((lhs in query and rhs in text and lhs not in text) or
                (rhs in query and lhs in text and rhs not in text)):
            return True
    if "肩" in query and "肩" not in text and re.search("脚|膝|髋|腿", text):
        return True
    return False


def _matched_phrase(target: str, caption: str) -> bool:
    # Ignore only function words that can split an otherwise exact phrase, e.g.
    # “脚尖做一个外旋”. All anatomical words and directions must remain in order.
    glue = r"(?:做一个|做一下|进行一次|进行|做出|做|的)"
    return re.sub(glue, "", target) in re.sub(glue, "", caption)


def _targets(note: str) -> list[str]:
    quoted = re.findall(r'[「“"‘『](.{1,60}?)[」”"’』]', note)
    if quoted:
        return [_compact(q) for q in quoted if _compact(q)]
    note = ORDINAL.sub(" ", ORDINAL_LIST.sub(" ", NO_MEDIA.sub(" ", note)))
    note = re.sub(r"#[\w]+", "", note)
    note = re.sub(
        rf"(?:每个|每段|每项|各自|分别|各)?(?:都)?(?:留|给|要|生成|配|截|带|附|加|保存|保留)?"
        rf"(?:上)?(?:一[个段张份])?\s*(?:{MEDIA}|时间戳|时间码|时间点|演示时间|起止时间|动作名称|名称|注意事项|讲解)",
        " ", note, flags=re.I,
    )
    note = re.sub(r"可直接播放|标明|标注|原作者|示范|演示|只需|仅需|仅要|并且|按时间顺序|按顺序|拆分|列出|提炼|分解", " ", note)
    notes = re.split(r"[，,；;。！!\n]", note)
    targets = []
    for clause in notes:
        # Delivery instructions in their own clause do not describe the target.
        if re.match(r"^(?:最好|优先|附上|配上|并附|记得|输出|要求|同时|每段|每个|每项|带上)", clause.strip()):
            continue
        clause = re.sub(rf"(?:第\s*)?{NUMBER}\s*(?:个|组|种|项|套)?(?=(?:关键|主要)?(?:动作|练习|步骤|片段))", "", clause)
        clause = re.sub(r"(?:并|然后)?(?:附|配|带)(?:上)?(?:截图|动图|短视频|图文|讲解).*", "", clause)
        cleaned = BOILERPLATE.sub(" ", clause)
        for word in re.split(r"\s+|[、/和与及或+]", cleaned):
            target = _compact(word)
            if len(target) >= 2 and target not in {"时间", "视频", "分别", "截屏", "只要", "进行", "各自", "生成"}:
                targets.append(target)
    return list(dict.fromkeys(targets))


def number_value(s: str) -> int:
    if s.isascii() and s.isdigit():
        return int(s[:4])
    return dict(zip("一二三四五六七八九十两", (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 2))).get(s, -1)


def _count(note: str) -> int:
    match = COUNT.search(note)
    if not match or note[max(match.start() - 1, 0):match.start()] == "第":
        return 0
    return max(0, number_value(match[1]))


TITLE_MERGE_SECONDS = 3


def _same_caption(a: str, b: str) -> bool:
    return a == b or a in b or b in a or SequenceMatcher(None, a, b).ratio() >= 0.6


def action_boundaries(rows: list[tuple[int, tuple]]) -> set[int]:
    """Start times of distinct actions, after merging repeated sightings of one title.

    OCR samples the same on-screen title on consecutive frames, sometimes with a misread
    character. Each repeat used to count as a new action and cut the previous clip to 1 s.
    A numbered title counts once per number; an unnumbered posture title is merged into a
    boundary seen up to TITLE_MERGE_SECONDS earlier. Different numbers are never merged,
    however close together they are.
    """
    out: set[int] = set()
    numbers: set[int] = set()
    last_title: tuple[int, str] | None = None
    for start, (kind, value) in sorted(rows, key=lambda r: (r[0], r[1][0] != "ordinal")):
        if kind == "ordinal":
            if value not in numbers:
                numbers.add(value)
                out.add(start)
            continue
        if kind == "chapter":
            out.add(start)
            continue
        near = any(start - TITLE_MERGE_SECONDS <= t <= start for t in out)
        repeat = last_title and start - last_title[0] <= TITLE_MERGE_SECONDS and _same_caption(value, last_title[1])
        last_title = (start, value)
        if not near and not repeat:
            out.add(start)
    return out


def select_steps(note: str, segments: list[dict], chapters: list[dict], duration: int, limit: int,
                 *, caption_source: str = "字幕", source_title: str = "") -> Selection:
    note = clean_instruction(note)
    limit = min(8, max(1, limit))
    def step(start, end, text, source):
        return {"start_sec": start, "end_sec": end, "title": text[:72],
                "explanation": f"{source} · {text[:450]}", "evidence_source": source}

    spans = list(SPAN.finditer(note))
    if spans:
        found, skipped, clipped = [], 0, False
        for m in spans:
            start = seconds(m["start"])
            end = seconds(m["end"]) if m["end"] else None
            if (duration and start >= duration) or (end is not None and end <= start):
                skipped += 1
                continue
            if end is not None and duration and end > duration:
                clipped = True
                end = duration
            if any(s["start_sec"] == start for s in found):
                continue
            item = step(start, end, f"指定位置 {m[0]}", "用户时间码")
            if duration:
                item["preview_limit_sec"] = duration
            found.append(item)
        found.sort(key=lambda s: s["start_sec"])
        msg = "部分时间码超出片长或顺序无效。" if skipped else ""
        if clipped:
            msg += "结束时间已截至片尾。"
        if len(found) > limit:
            msg += f"按本次上限保留前 {limit} 个位置。"
        return Selection(found[:limit], msg)

    targets = _targets(note)
    require_demonstration = bool(re.search(r"动作|演示|示范|练习", note) and
                                 not re.search(r"提到|提及|说到|警告|错误|不该|不要做|避免", note))
    ordinals = {number_value(n) for pattern in (ORDINAL_LIST, ORDINAL)
                for match in pattern.finditer(note) for n in re.findall(NUMBER, match[0])}
    count = len(ordinals) if ordinals else _count(note)
    # A count explicitly repeated in the source title scopes a request for its numbered
    # exercises. Every returned position still needs its own on-screen/subtitle evidence.
    scoped_topic = False
    if count and targets and _count(source_title) == count and all(t in _compact(source_title) for t in targets):
        scoped_topic = True
        targets = []
    rows = []
    context_rows, boundary_rows, chapter_ends = [], [], set()
    for source, items in (("章节", chapters), (caption_source, segments)):
        for item in items[:12000]:
            text = str(item.get("title") or item.get("text") or "").strip()
            try:
                start = int(item["start_sec"])
                end = int(item["end_sec"]) if item.get("end_sec") is not None else None
            except (KeyError, ValueError, TypeError, OverflowError):
                continue
            if not text or start < 0 or (duration and start >= duration):
                continue
            if end is not None:
                end = min(end, duration) if duration else end
                end = end if end > start else None
            compact = _compact(text)
            if source != "章节":
                context_rows.append((start, text))
            action = ORDINAL.search(text)
            if action or source == "章节" or item.get("kind") == "action_title":
                if action:
                    key = ("ordinal", number_value(re.search(NUMBER, action[0])[0]))
                elif source == "章节":
                    key = ("chapter", start)
                    if end:
                        chapter_ends.add(end)
                else:
                    key = ("title", compact)
                boundary_rows.append((start, key))
            terms = [t for t in targets if _matched_phrase(t, compact)]
            if require_demonstration and terms:
                if all(evidence_conflicts(t, text) for t in terms):
                    continue
            named = bool(item.get("kind") == "action_title" or (source != "画面文字（OCR）" and POSTURE.search(compact)))
            if not action and source != "章节" and not named and not targets:
                continue
            if ordinals:
                index = re.search(NUMBER, action[0]) if action else None
                if not index or number_value(index[0]) not in ordinals:
                    continue
            if targets and not terms:
                continue
            if not targets and not action and not named and NON_ACTION.match(text):
                continue
            rows.append((start, -len(terms), source, end, text, action[0] if action else ""))
    rows.sort(key=lambda r: (r[0], r[1], r[2] != "章节"))
    found = []
    seen_labels, seen_ordinals = set(), set()
    for start, _, source, end, text, marker in rows:
        label = _compact(text)
        ordinal = re.search(NUMBER, marker) if marker else None
        ord_key = number_value(ordinal[0]) if ordinal else None
        if label in seen_labels or (ord_key is not None and ord_key in seen_ordinals):
            continue
        if found and start - found[-1]["start_sec"] < (6 if caption_source == "画面文字（OCR）" else 3) and not marker:
            continue
        seen_labels.add(label)
        if ord_key is not None:
            seen_ordinals.add(ord_key)
        # A subtitle's end time only says when the words left the screen, not when the action ends.
        item = step(start, end if source == "章节" else None, text, source)
        if source != "章节" and end is not None:
            item["evidence_end_sec"] = end
        found.append(item)
    if not found:
        return Selection([], "现有字幕或章节未找到符合指令的时间依据。可回复具体时间码，如 01:20–01:26。")
    if count and len(found) < count:
        message = f"要求 {count} 项，找到 {len(found)} 项有时间依据的候选。"
    elif len(found) > limit and (not count or count > limit):
        message = f"按本次上限保留前 {limit} 个候选位置。"
    else:
        message = ""
    selected = found[:min(count, limit) if count else limit]
    if ordinals - seen_ordinals:
        message += "未找到明确编号：" + "、".join(map(str, sorted(ordinals - seen_ordinals))) + "。"
    if len(targets) > 1:
        unmatched = [term for term in targets if not any(_matched_phrase(term, _compact(s["title"])) for s in selected)]
        if unmatched:
            message += "未定位：" + "、".join(unmatched)[:100] + "。"
    context_rows.sort()
    boundaries = action_boundaries(boundary_rows) | chapter_ends
    for s in selected:
        start = s["start_sec"]
        stop = min((t for t in boundaries if t > start), default=duration or start + 15)
        s["preview_limit_sec"] = stop
        if caption_source == "画面文字（OCR）":
            continue
        # Never borrow explanations or warnings from the next step.
        if s["evidence_source"] == "章节" and s["end_sec"]:
            stop = min(stop, s["end_sec"])
        seen = {_compact(s["title"])}
        lines, warnings = [], []
        for t, text in context_rows:
            if t >= min(stop, start + 15):
                break
            if t < start or _compact(text) in seen:
                continue
            seen.add(_compact(text))
            bucket = warnings if NEGATION.search(text) or "注意" in text else lines
            if len(bucket) < 3:
                bucket.append(f"{t//60:02}:{t%60:02} · {text[:160]}")
        if lines:
            s["explanation"] += f"\n{caption_source}原文\n" + "\n".join(lines)
        if warnings:
            s["precautions"] = "\n".join(warnings)
    if caption_source == "画面文字（OCR）":
        for s in selected:
            if s["evidence_source"] != caption_source:
                continue
            start = s["start_sec"]
            s["evidence_start_sec"], s["evidence_end_sec"] = start, s.get("evidence_end_sec", s["end_sec"])
            # One sampled subtitle is an observation, never the full duration of an action.
            s["end_sec"] = None
            observed = []
            seen = {_compact(s["title"])}
            next_anchor = min((r["start_sec"] for r in found if r["start_sec"] > start), default=duration or start + 17)
            next_anchor = min(next_anchor, s["preview_limit_sec"])
            context = [r for r in segments if start < r["start_sec"] < min(next_anchor, start + 17)]
            nearby = [r for r in context if r["start_sec"] <= start + 9]
            for r in nearby:
                text = str(r.get("text") or "").strip()
                key = _compact(text)
                if not key or key in seen:
                    continue
                if ORDINAL.search(text):
                    if r["start_sec"] - start < 3:
                        continue
                    break
                if any(key in ref or ref in key for ref in seen):
                    continue
                seen.add(key)
                observed.append((r["start_sec"], text))
                if len(observed) == 3:
                    break
            if observed:
                if re.fullmatch(ORDINAL, s["title"]):
                    s["title"] += " · " + observed[0][1][:32]
                s["explanation"] += "\n" + "\n".join(f"{int(t) // 60:02d}:{int(t) % 60:02d} · {v[:160]}" for t,v in observed)
            # Prefer a subsequent, actually observed movement cue to a spoken introduction.
            # This changes the preview only. Its source time and wording stay visible on the card.
            if not targets:
                best = None
                for row in context:
                    caption = row["text"]
                    if re.search(r"不要|避免|不用|不是|首先|准备|注意|第.{0,3}个动作", caption):
                        continue
                    strong = re.search(r"上举|举起|往上举|蹲起|下蹲|蹲下|外旋|内旋|伸直|屈伸|点击|按下|拉到|推到", caption)
                    cue = strong or re.search(r"抬起|抬高|抬腿|向后抬|抓住|屈膝|伸膝|转体|下拉|抬到", caption)
                    if cue:
                        rank = (bool(strong), -row["start_sec"])
                        if best is None or rank > best[0]:
                            best = (rank, row["start_sec"], caption)
                if best:
                    _, cue_time, cue_text = best
                    s["preview_sec"] = min(int(cue_time + 1), int(next_anchor - 1))
                    s["preview_limit_sec"] = next_anchor
                    s["explanation"] += f"\n预览依据 {int(cue_time)//60:02d}:{int(cue_time)%60:02d} · {cue_text[:160]}"
    if scoped_topic:
        for s in selected:
            s["explanation"] += f"\n主题来自原片标题《{source_title[:100]}》，时间点来自上列证据。"
    return Selection(selected, message)

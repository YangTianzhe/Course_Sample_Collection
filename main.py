"""Collect current-term Canvas TA course samples."""

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import keyring
import pikepdf
import requests
from keyring.errors import KeyringError

from canvas import Canvas, InvalidToken
from samples import (
    BANDS,
    MAX_SAMPLE_ATTEMPTS,
    annotate_pdf,
    pdf_urls,
    score_text,
    select_samples,
    student_id,
)

MAX_WORKERS = 8
ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT / "output"
TEMPLATES = ROOT / "sample_explaination"
ERRORS = (
    pikepdf.PdfError,
    pikepdf.PasswordError,
    OSError,
    RuntimeError,
    ValueError,
    KeyError,
    TypeError,
    requests.RequestException,
)


def short_term(name: str) -> str:
    match = re.search(r"(\d{4})-(\d{4})\s+(Fall|Spring|Summer)\b", name)
    if not match:
        raise ValueError(f"无法识别学期名称 {name}")
    first, second, season = match.groups()
    year = first if season == "Fall" else second
    return year[-2:] + season[:2].upper()


def course_number(raw: str) -> str | None:
    match = re.search(r"\b([A-Z]+\d{4}[A-Z]*?)(?:(?:FA|SP|SU)\d{4})?\b", raw)
    return match.group(1) if match else None


def ta_courses(courses: list[dict], now: datetime) -> list[dict]:
    terms: dict[int, datetime] = {}
    for course in courses:
        term = course.get("term") or {}
        start, end = term.get("start_at"), term.get("end_at")
        if end and (not start or datetime.fromisoformat(start) <= now):
            finish = datetime.fromisoformat(end)
            if now < finish:
                terms[term["id"]] = finish
    if not terms:
        raise ValueError("无法从 Canvas 学期日期判断当前学期")
    # Some Canvas terms have no start date. Prefer the earliest upcoming end.
    current = min(terms, key=terms.__getitem__)
    return [
        course
        for course in courses
        if (course.get("term") or {}).get("id") == current
        and any(e.get("type") == "ta" for e in course.get("enrollments") or [])
        and "ta training"
        not in f"{course.get('course_code')} {course.get('name')}".lower()
    ]


def unique_name(name: str, item_id: int, used: set[str]) -> str:
    title = re.sub(r'[\s_<>:"/\\|?*\x00-\x1f]+', "_", name.strip().rstrip(". "))
    if not title or re.fullmatch(r"(?i)(con|prn|aux|nul|com\d|lpt\d)(\..*)?", title):
        title = f"Group_{item_id}"
    while title.casefold() in used:
        title += f"_{item_id}"
    used.add(title.casefold())
    return title


def explain(path: Path, name: str, scores: dict[str, str], sample_names: dict[str, str]) -> str:
    if path.exists() and path.read_text(encoding="utf-8-sig").strip():
        return "已有说明，请核对"
    if scores:
        template = "same_score" if len(scores) == 1 else "no_normal"
    elif "attendance" in name.lower() or "quiz" in name.lower():
        template = "attendance"
    else:
        path.write_text("".join(f"{item}\n" for item in sample_names.values()), encoding="utf-8")
        return "无 PDF，待填写说明"
    text = (TEMPLATES / f"{template}.txt").read_text(encoding="utf-8-sig")
    path.write_text(
        text.format(assignment_name=name, score=scores.get("excellent"), **scores),
        encoding="utf-8",
    )
    return "已生成说明"


def prepare_sample(
    api: Canvas, candidates: list[dict], points: float | None, name: str
):
    """Only commit a submission once all of its attachments are ready."""
    candidates = candidates[:MAX_SAMPLE_ATTEMPTS]
    for attempt, row in enumerate(candidates, 1):
        files = {}
        try:
            for index, url in enumerate(pdf_urls(row), 1):
                suffix = "" if index == 1 else f"_{index}"
                files[f"{name}{suffix}.pdf"] = annotate_pdf(api.download(url), row, points)
            return files, row
        except ERRORS:
            if attempt == len(candidates):
                raise
    raise ValueError("没有可用的 PDF 样本")


def collect_assignment(
    api: Canvas, endpoint: str, assignment: dict, folder: Path, stem: str, sid: str
) -> tuple[str, bool, list[str]]:
    rows = api.items(f"{endpoint}/{assignment['id']}/submissions", include="user")
    samples = select_samples(rows)
    sample_names = {label: f"{stem}_{label}_{sid}" for label in BANDS}
    points = assignment.get("points_possible")
    written = set()
    scores = {}
    errors = []
    review = []
    chosen = {}
    for label, candidates in samples.items():
        if label == "normal":
            low = chosen.get("poor", samples["poor"][0])["score"]
            high = chosen.get("excellent", samples["excellent"][0])["score"]
            candidates = [r for r in candidates if low < r["score"] < high]
        try:
            files, row = prepare_sample(
                api, candidates, points, sample_names[label]
            )
            for filename, data in files.items():
                path = folder / filename
                path.write_bytes(data)
                written.add(path)
            chosen[label] = row
            scores[label] = score_text(row, points)
        except ERRORS as exc:
            errors.append(f"{label} 失败 ({error_text(exc)})")

    info = [
        f"{label} {scores[label]} (P{chosen[label]['percentile']:.1f})"
        for label in BANDS
        if label in chosen
    ]
    missing = [
        label for label in ("excellent", "normal", "poor") if label not in scores
    ]
    warnings = []
    if missing:
        review.append("样本缺失或不完整")
        warnings.append("缺少 " + ", ".join(missing))
    note = folder / f"{stem}_explaination.txt"
    if errors:
        warnings.extend(errors)
    elif len(scores) < 3:
        result = explain(note, assignment["name"], scores, sample_names)
        warnings.append(f"{result} {note.name}")
        review.append(
            "自动填充说明" if result == "已生成说明" else "待人工填写或核对说明"
        )
    elif note.exists():
        warnings.append(f"请核对旧说明 {note.name}")
        review.append("待人工填写或核对说明")
    pattern = rf"{re.escape(stem)}_(excellent|normal|poor)_{sid}(_\d+)?\.pdf"
    for old in folder.iterdir():
        if old not in written and re.fullmatch(pattern, old.name, re.IGNORECASE):
            warnings.append(f"请核对旧文件 {old.name}")
            if "旧文件" not in review:
                review.append("旧文件")
    status = ", ".join(info) or "未收集到样本"
    return "\n - ".join([status, *warnings]), bool(errors), review


def error_text(exc: Exception) -> str:
    # Network exception messages may contain signed download URLs.
    return str(exc) if type(exc) is ValueError else type(exc).__name__


def collect_course(api: Canvas, course_id: int, folder: Path, sid: str) -> bool:
    endpoint = f"courses/{course_id}"
    groups = api.items(f"{endpoint}/assignment_groups")
    assignments = api.items(f"{endpoint}/assignments")
    used = set()
    folders = {
        g["id"]: folder / unique_name(g["name"], g["id"], used)
        for g in sorted(groups, key=lambda g: g["id"])
    }
    folder.mkdir(parents=True, exist_ok=True)
    names = {}
    lines = []
    failed = False
    sections = {
        title: []
        for title in (
            "样本缺失或不完整",
            "处理失败",
            "自动填充说明",
            "待人工填写或核对说明",
            "旧文件",
        )
    }

    def assignment_order(assignment: dict):
        parts = re.split(r"(\d+)", assignment["name"].casefold())
        return [int(p) if p.isdecimal() else p for p in parts], assignment["id"]

    ordered = sorted(assignments, key=assignment_order)
    # Reserve filenames before dispatch so colliding names always get the same suffix.
    stems = {}
    for assignment in ordered:
        used = names.setdefault(assignment.get("assignment_group_id"), set())
        stems[assignment["id"]] = unique_name(
            assignment["name"], assignment["id"], used
        )

    def process(assignment):
        try:
            group = folders[assignment["assignment_group_id"]]
            group.mkdir(exist_ok=True)
            stem = stems[assignment["id"]]
            status, error, review = collect_assignment(
                api, f"{endpoint}/assignments", assignment, group, stem, sid
            )
            if error:
                review.append("处理失败")
            return f"{group.name}/{stem}: {status}", error, review
        except ERRORS as exc:
            line = f"{assignment['name']}: 处理失败\n - {error_text(exc)}"
            return line, True, ["处理失败", "样本缺失或不完整"]

    # map yields results in input order, even when later assignments finish first.
    with ThreadPoolExecutor(
        max_workers=MAX_WORKERS, thread_name_prefix="assignment"
    ) as pool:
        for index, (line, error, review) in enumerate(pool.map(process, ordered), 1):
            failed |= error
            line = f"[{index}/{len(ordered)}] {line}"
            print(line, flush=True)
            for title in review:
                sections[title].append(line)
            lines.append(line)

    summary = [
        f"Canvas 课程 {course_id} | {folder.name} | 共 {len(lines)} 项作业",
        "选样策略："
        + " | ".join(
            f"{label} P{target} (P{low}–P{high})"
            for label, (target, low, high) in BANDS.items()
        ),
        "请人工检查缺失样本、处理失败项及所有说明文件，确认后再归档。",
        "同分或只有两档也会列入缺失清单。处理失败的作业可能尚未核实，分类可重叠。",
    ]
    for title, entries in sections.items():
        summary.extend(["", f"[{title}] {len(entries)} 项", *entries])
    summary.extend(["", "[全部作业]", *lines])
    log = folder / "summary.log"
    log.write_text("\n".join(summary) + "\n", encoding="utf-8-sig")
    print(f"请人工检查样本及说明文件，详见 {log}", flush=True)
    return failed


def login() -> tuple[Canvas, str]:
    saved = keyring.get_password("Canvas", "API_Key")
    token = saved
    while True:
        if not token:
            token = input("请输入 Canvas API Key（输入可见，直接回车退出）：").strip()
            if not token:
                raise SystemExit("已取消登录")

        api = Canvas(token)
        try:
            profile = api.profile()
        except InvalidToken:
            print("登录失败（HTTP 401），请检查 API Key 是否正确或已过期。")
            token = None
            continue
        except requests.RequestException as exc:
            raise ValueError(
                f"无法获取 Canvas 个人资料（{type(exc).__name__}），请检查网络及服务状态"
            ) from None
        except ValueError as exc:
            raise ValueError(f"获取 Canvas 个人资料失败（{exc}）") from None

        if not isinstance(profile, dict) or not profile.get("name"):
            raise ValueError("Canvas 个人资料缺少姓名，请检查返回数据")
        sid = student_id(profile)
        if token != saved:
            keyring.set_password("Canvas", "API_Key", token)
        print(f"成功登录 Canvas | 姓名：{profile['name']} | 学号：{sid}", flush=True)
        return api, sid


def main() -> int:
    api, sid = login()
    courses = ta_courses(api.items("courses", include="term"), datetime.now(UTC))
    if not courses:
        print("当前学期没有符合条件的 TA 课程")
        return 0

    used = set()
    failed = False
    for course in sorted(courses, key=lambda c: c["id"]):
        try:
            code = course_number(course.get("course_code") or "")
            if not code:
                raise ValueError("无法识别课程编号")
            term = short_term(course["term"]["name"])
            folder = OUTPUT / unique_name(
                f"{code}_Sample_{sid}_{term}", course["id"], used
            )
            print("")
            print(f"Canvas {course['id']} -> {folder}", flush=True)
            failed |= collect_course(api, course["id"], folder, sid)
        except ERRORS as exc:
            print(f"课程 {course['id']} 失败 ({error_text(exc)})")
            failed = True
    return int(failed)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (*ERRORS, KeyringError) as exc:
        raise SystemExit(error_text(exc)) from None

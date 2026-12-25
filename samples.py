"""Choose distinct score levels and mark the first page of each PDF."""

from datetime import datetime

from io import BytesIO

import pikepdf as pdf


def student_id(user: dict) -> str:
    for key in ("sis_user_id", "login_id"):
        value = str(user.get(key))
        if value.isascii() and value.isdecimal():
            return value
    raise ValueError("缺少数字学号或登录号")


def pdf_urls(row: dict) -> list[str]:
    return [
        file["url"] for file in row.get("attachments") or []
        if file.get("filename", "").lower().endswith(".pdf")
    ]


MAX_SAMPLE_ATTEMPTS = 5
# Target percentile and preferred interval, in percent.
BANDS = {"excellent": (90, 80, 100), "normal": (50, 20, 80), "poor": (10, 0, 20)}


def select_samples(rows: list[dict]) -> dict[str, list[dict]]:
    groups = {}
    for row in sorted(rows, key=lambda r: r["id"]):
        if (row.get("score") is not None and not row.get("excused")
                and row.get("grade_matches_current_submission") is not False
                and pdf_urls(row)):
            groups.setdefault(row["score"], []).append(row)
    if not groups:
        return {}

    scores = sorted(groups)
    total = sum(map(len, groups.values()))
    below = 0
    ranks = {}
    for score in scores:
        count = len(groups[score])
        ranks[score] = 100 * (below + count / 2) / total
        below += count

    def ranked(label, levels):
        target, lower, upper = BANDS[label]

        # Within each band try two students per score before revisiting large ties.
        candidates = []
        for score in levels:
            rank = ranks[score]
            outside = not lower <= rank <= upper
            distance = round(abs(rank - target), 10)
            group = groups[score]
            for index, row in enumerate(group[:MAX_SAMPLE_ATTEMPTS]):
                key = (outside, index >= 2, distance, group[0]["id"], row["id"])
                candidates.append((key, dict(row, percentile=rank)))
        candidates.sort(key=lambda item: item[0])
        return [row for _, row in candidates]

    if len(scores) == 1:
        return {"excellent": ranked("excellent", scores)}
    if len(scores) == 2:
        return {"excellent": ranked("excellent", scores[1:]), "poor": ranked("poor", scores[:1])}

    # Reserve a middle grade. Final normal candidates depend on the actual extremes.
    normal = ranked("normal", scores[1:-1])
    pivot = scores.index(normal[0]["score"])
    return {
        "excellent": ranked("excellent", scores[pivot + 1:]),
        "poor": ranked("poor", scores[:pivot]),
        "normal": normal,
    }


def late_label(chosen: dict) -> str:
    """Respect Canvas's late flag and the individual submission deadline."""
    if chosen.get("late") is False:
        return ""
    seconds = chosen.get("seconds_late")
    if seconds is None and chosen.get("submitted_at") and chosen.get("cached_due_date"):
        submitted = datetime.fromisoformat(chosen["submitted_at"])
        due = datetime.fromisoformat(chosen["cached_due_date"])
        seconds = (submitted - due).total_seconds()
    if seconds is None or seconds <= 0:
        return "    Late: N/A" if chosen.get("late") else ""
    hours = seconds / 3600
    duration = "<0.01" if hours < 0.01 else f"{hours:.2f}"
    return f"    Late: {duration} h"


def score_text(row: dict, points: float | None) -> str:
    score = f"{row['score']:g}"
    return score if points is None else f"{score}/{points:g}"


def student_label(row: dict, points: float | None) -> str:
    number = student_id(row.get("user") or {})
    return f"Student ID: {number}    Score: {score_text(row, points)}{late_label(row)}"


def annotate_pdf(data: bytes, row: dict, points: float | None) -> bytes:
    """Append a text overlay without rotating or rasterizing the original pages."""
    text = student_label(row, points)
    output = BytesIO()
    with pdf.open(BytesIO(data)) as doc:
        if not doc.pages:
            raise ValueError("PDF 没有页面")
        page = doc.pages[0]
        left, bottom, right, top = map(float, page.cropbox)
        width, height = right - left, top - bottom
        rotation = page.rotation
        if rotation in (90, 270):
            width, height = height, width
        if min(width, height) <= 0:
            raise ValueError("PDF 页面尺寸无效")

        # Origin at the displayed top left, with positive y pointing up.
        transform = {
            0: (1, 0, 0, 1, left, top),
            90: (0, 1, -1, 0, left, bottom),
            180: (-1, 0, 0, -1, right, bottom),
            270: (0, -1, 1, 0, right, top),
        }[rotation]
        font = pdf.Dictionary(Type=pdf.Name.Font, Subtype=pdf.Name.Type1,
                              BaseFont=pdf.Name("/Helvetica-Bold"))
        name = page.add_resource(font, pdf.Name.Font)
        size = min(width / 42, height / 5, width / (0.75 * len(text) + 3))

        # Isolate the label from any transforms or clipping left by the source.
        page.contents_add(b"q\n", prepend=True)
        page.contents_add(
            b"\nQ q " + pdf.Matrix(*transform).encode() + b" cm\n"
            + f"BT 0.8 0 0 rg {name} {size:.4f} Tf {size:.4f} {-1.35 * size:.4f} Td ".encode()
            + pdf.String(text).unparse() + b" Tj ET Q\n"
        )
        doc.save(output)
    return output.getvalue()

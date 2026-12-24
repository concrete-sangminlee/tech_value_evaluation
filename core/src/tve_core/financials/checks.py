"""읽은 값을 다시 살피기: 비율만 적힌 표, 주석 번호로 보이는 숫자, 제목보다 숫자가 많은 표.

한 행만 보아서는 알 수 없고 같은 표의 다른 행과 견주어야 드러나는 문제를 찾아, 값을 버리거나 알린다.
"""

from __future__ import annotations

from itertools import groupby

from ..documents.models import Block
from .accounts import parse_number
from .captions import MAYBE_RATES, SURE_RATES
from .columns import MIXED_DOUBT, SMALL, Fit, Header, by_order, has_rates, rate_for_year
from .context import ContextReader
from .state import Dropped, Row

_FAR = 10_000  # 옆 해의 금액이 이보다 크면 두 자리 이하의 숫자는 주석 번호일 수 있다
_NEAR = 100  # 오른쪽 끝에 비고 열이 있으면 이만한 금액 옆의 작은 숫자도 주석 번호일 수 있다
_NOTE_DOUBT = (
    "작은 숫자가 주석 번호이고 한 해의 금액이 빈 행일 수 있습니다. 금액과 기간을 원문과 비교하세요"
)


class CheckReader(ContextReader):
    """같은 표의 행끼리 견주어 값을 살핀다."""

    _mixed: list[Header]
    _noted: list[Header]
    _doubtful: list[Block]
    _small: list[tuple[Header, Block]]
    _crowded: list[tuple[Header, Block]]  # 제목의 열보다 숫자가 많아 버린 행
    _ordered: list[tuple[Header, Block]]  # 증감으로 확인하지 못하고 순서로 읽은 행
    _rated: list[Header]  # '증감'이라고만 적은 열이 비율임을 다른 행에서 확인한 표의 제목
    _rate_last: list[tuple[Header, Block, str]]  # 그 열이 비율이면 끝의 금액이 비율인 행과 까닭
    _remark_noted: list[Header]  # 끝의 비고 열에 번호가 적힌 행이 있는 표의 제목
    _remark_small: list[tuple[Header, Block]]  # 비고 앞의 금액이 한두 자리인 행

    def _report_doubts(self) -> None:
        """확실하지 않지만 읽은 행을 까닭마다 한 번씩 알린다."""
        doubts: dict[str, list[str]] = {}
        for r in self.rows:
            doubt = r.doubt or (MIXED_DOUBT if r.paired in self._mixed else "")
            noted = any(b is r.block and h in self._noted for h, b in self._small)
            if not doubt and (noted or any(b is r.block for b in self._doubtful)):
                doubt = _NOTE_DOUBT
            if doubt and r.block.text not in doubts.setdefault(doubt, []):
                doubts[doubt].append(r.block.text)
        for doubt, texts in doubts.items():
            more = f" 등 {len(texts)}개 행" if len(texts) > 1 else " 행"
            self.warnings.append(f"'{texts[0][:60]}'{more}: {doubt}")

    def _doubt_scale(self) -> None:
        """다른 표의 금액보다 훨씬 작은 수만 있는 표: 회전일수나 비율일 수 있다."""
        largest: dict[int, float] = {}
        count: dict[int, int] = {}
        for r in self.rows:
            if r.source >= 0 and r.value:
                won = abs(r.value) * (r.unit.won_multiplier if r.unit else 1)
                largest[r.source] = max(largest.get(r.source, 0), won)
                count[r.source] = count.get(r.source, 0) + 1
        top = max(largest.values(), default=0)
        for n, won in largest.items():
            small = [r for r in self.rows if r.source == n]
            if count[n] > 1 and won * 5000 < top and all(abs(r.value) < 1000 for r in small):
                self.sources[n].doubts.append(
                    f"'{small[0].block.text[:40]}'이 있는 표의 숫자가 다른 표의 금액보다 매우 "
                    "작습니다. 금액이 아니라 일수나 비율이면 쓸 수 없으니 단위를 확인하세요"
                )

    def _drop_shares(self) -> None:
        """비율만 적힌 표의 값을 버린다: 매출액이 모두 100이거나 비율 표에 작은 수만 있다."""
        tables: dict[int, list[Row]] = {}
        for r in self.rows:
            tables.setdefault(r.source, []).append(r)
        for source, rows in tables.items():
            sales = [r for r in rows if r.account == "revenue"]
            shared = bool(sales) and all(r.value == 100 for r in sales) and len(rows) > len(sales)
            shared = shared and (len(sales) > 1 or "100.0" in sales[0].block.text)
            rates = self.sources[source].rates if source >= 0 else ""
            named = rates in ("%", SURE_RATES) or (rates == MAYBE_RATES and not sales)
            if (shared or named) and all(abs(r.value) < 1000 for r in rows):
                why = "매출액을 100으로 놓은 비율로 보여" if shared else "비율을 적은 표로 보여"
                self.rows = [r for r in self.rows if r.source != source]
                self.dropped.extend(
                    Dropped(r.account, None, r.block.text, why, frozenset({abs(r.value)}), True)
                    for r in rows
                )

    def _watch_unmatched(self, header: Header, tokens: list[str], block: Block) -> None:
        """이름을 모르는 행에도 주석 번호가 붙어 있으면 제목에 주석 열이 없는 표로 적어 둔다."""
        fit = by_order(header, tokens)
        if isinstance(fit, Fit):
            self._watch_notes(header, fit, tokens, block)

    def _watch_notes(self, header: Header, fit: Fit, tokens: list[str], block: Block) -> None:
        """제목에 주석 열이 없는데 앞에 주석 번호가 붙은 행이 있는 표를 적어 둔다.

        그런 표의 '이자비용 17 3,200'은 첫 숫자가 주석 번호이고 한 해가 빈 행일 수 있다.
        """
        amounts = [abs(v or 0) for _, v in fit.amounts]
        last = parse_number(tokens[-1])
        written = [c for c in header.order() if c.holds != "text"]
        ends = header.known and written[-1].period is not None
        small = ends and len(amounts) > 1 and SMALL.match(tokens[-1]) and last
        remark = not header.width and header.known and header.order()[-1].holds == "text"
        far = max(_NEAR, 5 * abs(last or 0)) if remark else _FAR
        if small and amounts[-1] == last and amounts[-2] >= far:
            self._doubtful.append(block)  # '감가상각비 12,000 5'의 5는 주석 번호일 수 있다
        if header.has_note or not fit.amounts or not SMALL.match(tokens[0]):
            return
        first = parse_number(tokens[0])
        if len(amounts) > 1 and first and amounts[0] == first and amounts[1] >= _FAR:
            self._doubtful.append(block)
        if fit.amounts[0][1] != first:
            self._noted.append(header)
        elif len(fit.amounts) == 1 or abs(fit.amounts[1][1] or 0) >= 100:
            self._small.append((header, block))

    def _report_dash(self, header: Header, fit: Fit, tokens: list[str], block: Block) -> None:
        columns = [c for c in header.order() if c.holds != "text"]
        dashes = [n for n, t in enumerate(tokens, 1) if t in {"-", "−", "–"}]
        count = sum(1 for c in columns if c.period)
        if not dashes or not any(c.kind == "skip" for c in columns[-2:]):
            return
        if len(fit.amounts) == count and len(tokens) < len(columns):
            end = "끝 " if dashes[-1] == len(tokens) else ""
            self.warnings.append(
                f"'{block.text[:60]}' 행의 {end}'-'를 금액 0으로 읽었습니다. 증감 열의 "
                "표시이고 한 해의 금액이 빈 것이면 기간이 틀리니 확인하세요"
            )

    def _drop_crowded(self) -> None:
        """제목에 없는 숫자가 붙은 행이 더 많은 글줄 표에서 숫자가 모자란 행의 값도 버린다.

        그런 표의 '이자비용 3,000 0.2'는 한 해가 비고 구성비나 증감액이 그 자리에 온 행이다.
        """
        told = "같은 표의 다른 행에 제목에 없는 숫자가 더 있어 어느 해의 금액인지 알 수 없어"
        for header in {id(h): h for h, _ in self._crowded}.values():
            more = sum(1 for h, _ in self._crowded if h is header)
            read = [b for h, b in self._ordered if h is header]
            if 0 < len(read) <= more:
                self._drop_rows(read, told)
        for header, block, reason in self._rate_last:
            if any(header is h for h in self._rated):
                self._drop_rows([block], reason)
        note = "마지막 숫자가 비고의 주석 번호이고 한 해의 금액이 빈 것으로 보여"
        self._drop_rows(
            [b for h, b in self._remark_small if any(h is n for n in self._remark_noted)], note
        )

    def _drop_rows(self, blocks: list[Block], reason: str) -> None:
        dropped = [r for r in self.rows if any(r.block is b for b in blocks)]
        self.rows = [r for r in self.rows if all(r.block is not b for b in blocks)]
        for block, rows in groupby(dropped, lambda r: id(r.block)):
            r = next(iter(rows))
            numbers = frozenset(abs(o.value) for o in dropped if id(o.block) == block and o.value)
            self.dropped.append(Dropped(r.account, None, r.block.text, reason, numbers))

    def _watch_order(self, header: Header, fit: Fit | str, tokens: list[str], block: Block) -> None:
        """글줄 표에서 제목의 열보다 숫자가 많은 행과, 그보다 적어도 읽은 행을 적어 둔다."""
        written = header.order()
        columns = [c for c in written if c.kind != "note" and c.holds != "text"]
        if not header.known or header.width:
            return
        if isinstance(fit, str):
            if len(tokens) > len(written) + header.has_note:
                self._crowded.append((header, block))
            return
        if has_rates(header, tokens, fit):
            self._rated.append(header)
        elif reason := rate_for_year(written, tokens, fit.amounts, rated=True):
            self._rate_last.append((header, block, reason))
        if len(tokens) <= len(columns) and len(fit.amounts) > 1 and not fit.sure:
            self._ordered.append((header, block))
        if written[-1].holds != "text" or not SMALL.match(tokens[-1]) or tokens[-1] == "0":
            return
        if fit.amounts[-1][1] == parse_number(tokens[-1]) and len(tokens) <= len(columns):
            self._remark_small.append((header, block))
        elif len(tokens) >= len(columns):
            self._remark_noted.append(header)

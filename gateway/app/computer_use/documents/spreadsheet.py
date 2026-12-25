"""Excel (.xlsx) Spreadsheet Builder & Independent Verifier using openpyxl."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.intelligence.verifier import VerificationEngine, VerificationReport
from app.security.workspace_jail import WorkspaceJail
from app.workspace import WORKSPACE


class SpreadsheetBuilder:
    """Creates, reads, and independently verifies Excel (.xlsx) workbooks inside a jailed workspace."""

    def __init__(self, *, workspace_root: Path | None = None) -> None:
        self._workspace_root = Path(workspace_root or WORKSPACE).resolve()
        self._jail = WorkspaceJail(self._workspace_root)

    def create_workbook(
        self,
        rel_path: str,
        *,
        sheet_name: str = "Results",
        headers: list[str],
        rows: list[list[Any]],
        extra_sheets: dict[str, tuple[list[str], list[list[Any]]]] | None = None,
    ) -> dict[str, Any]:
        """Write a styled .xlsx workbook and independently verify its integrity on disk."""
        import openpyxl
        from openpyxl.styles import Font, PatternFill

        target = self._jail.resolve_path(rel_path)
        if target.suffix.lower() != ".xlsx":
            target = target.with_suffix(".xlsx")
        target.parent.mkdir(parents=True, exist_ok=True)

        wb = openpyxl.Workbook()
        ws = wb.active
        assert ws is not None
        ws.title = (sheet_name or "Results")[:31]

        def _populate(sheet: Any, cols: list[str], data_rows: list[list[Any]]) -> None:
            sheet.append(cols)
            header_font = Font(bold=True, color="FFFFFF")
            header_fill = PatternFill(start_color="1E3A8A", end_color="1E3A8A", fill_type="solid")
            for cell in sheet[1]:
                cell.font = header_font
                cell.fill = header_fill
            for row in data_rows:
                sheet.append([("" if v is None else v) for v in row])
            sheet.freeze_panes = "A2"
            for col_idx, col_name in enumerate(cols, start=1):
                max_len = len(str(col_name))
                for r in data_rows[:200]:
                    if col_idx - 1 < len(r):
                        max_len = max(max_len, min(60, len(str(r[col_idx - 1] or ""))))
                col_letter = openpyxl.utils.get_column_letter(col_idx)
                sheet.column_dimensions[col_letter].width = min(64, max(12, max_len + 3))

        _populate(ws, headers, rows)
        for s_name, (s_cols, s_rows) in (extra_sheets or {}).items():
            sub_ws = wb.create_sheet(title=s_name[:31])
            _populate(sub_ws, s_cols, s_rows)

        wb.save(str(target))
        wb.close()

        verification: VerificationReport = VerificationEngine.verify_spreadsheet_artifact(
            target,
            expected_sheet=ws.title,
            min_data_rows=len(rows) if rows else 0,
            required_columns=headers,
        )
        return {
            "path": str(target),
            "relative_path": target.relative_to(self._workspace_root).as_posix(),
            "sheet_name": ws.title,
            "row_count": len(rows),
            "columns": list(headers),
            "size_bytes": target.stat().st_size,
            "verified": verification.independently_verified,
            "verification": verification.to_dict(),
        }

    def read_workbook(self, rel_path: str, *, sheet_name: str | None = None) -> dict[str, Any]:
        import openpyxl

        target = self._jail.resolve_path(rel_path)
        if not target.is_file():
            raise FileNotFoundError(f"Workbook not found: {rel_path}")
        wb = openpyxl.load_workbook(str(target), read_only=True, data_only=True)
        try:
            ws = wb[sheet_name] if (sheet_name and sheet_name in wb.sheetnames) else wb.active
            assert ws is not None
            raw_rows = [list(r) for r in ws.iter_rows(values_only=True)]
            headers = [str(c or "") for c in (raw_rows[0] if raw_rows else [])]
            data = raw_rows[1:] if len(raw_rows) > 1 else []
            return {
                "path": str(target),
                "sheets": list(wb.sheetnames),
                "active_sheet": ws.title,
                "headers": headers,
                "rows": data,
                "row_count": len(data),
            }
        finally:
            wb.close()

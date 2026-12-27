"""Workbook-rendering exceptions shared by the reporting package."""


class ReportError(ValueError):
    """Reject an invalid report contract before producing a workbook."""

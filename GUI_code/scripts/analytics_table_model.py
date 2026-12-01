import math

import pandas as pd
from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt
from PySide6.QtGui import QBrush, QColor, QFont


_INTEGER_COLUMNS = {"Number_of_nodes", "Mode_Index"}
_TWO_DECIMAL_COLUMNS = {"Displacement_Ratio", "Stress_Gain [MPa/µm]"}
_YIELD_COLORS = {
    "Pass": ("#1B5E20", "#E8F5E9", True),
    "Fail": ("#B71C1C", "#FFEBEE", True),
}


class DataFrameTableModel(QAbstractTableModel):
    """Qt table model bridge for displaying a pandas DataFrame."""

    def __init__(self, dataframe, parent=None):
        super().__init__(parent)
        self._df = dataframe.copy() if dataframe is not None else pd.DataFrame()

    def set_dataframe(self, dataframe):
        self.beginResetModel()
        self._df = dataframe.copy() if dataframe is not None else pd.DataFrame()
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        if parent.isValid():
            return 0
        return len(self._df.index)

    def columnCount(self, parent=QModelIndex()):
        if parent.isValid():
            return 0
        return len(self._df.columns)

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None

        if role == Qt.TextAlignmentRole:
            return Qt.AlignCenter

        value = self._df.iat[index.row(), index.column()]
        col_name = str(self._df.columns[index.column()])

        if col_name == "Yield_Status":
            status_text = "" if pd.isna(value) else str(value).strip()
            style = _YIELD_COLORS.get(status_text)
            if role == Qt.ForegroundRole:
                fg_hex = style[0] if style is not None else "#616161"
                return QBrush(QColor(fg_hex))
            if role == Qt.BackgroundRole:
                return QBrush(QColor(style[1])) if style is not None else None
            if role == Qt.FontRole:
                if style is not None and style[2]:
                    font = QFont()
                    font.setBold(True)
                    return font
                return None

        if role != Qt.DisplayRole:
            return None

        if pd.isna(value):
            return "--"

        if col_name in _INTEGER_COLUMNS:
            try:
                num = float(value)
                if math.isfinite(num):
                    return f"{int(round(num))}"
            except (ValueError, TypeError):
                pass
            return str(value)

        if col_name in _TWO_DECIMAL_COLUMNS:
            try:
                num = float(value)
                if math.isfinite(num):
                    return f"{num:.2f}"
            except (ValueError, TypeError):
                pass
            return str(value)

        if index.column() >= 3:
            try:
                num = float(value)
                if math.isfinite(num):
                    return f"{num:.1f}"
            except (ValueError, TypeError):
                pass
        return str(value)

    def flags(self, index):
        if not index.isValid():
            return Qt.NoItemFlags
        col_name = self._df.columns[index.column()]
        if col_name == "Mode_Index":
            return Qt.ItemIsSelectable | Qt.ItemIsEnabled | Qt.ItemIsEditable
        return Qt.ItemIsSelectable | Qt.ItemIsEnabled

    def setData(self, index, value, role=Qt.EditRole):
        if not index.isValid() or role != Qt.EditRole:
            return False
        col_name = self._df.columns[index.column()]
        if col_name != "Mode_Index":
            return False
        try:
            self._df.iat[index.row(), index.column()] = int(value)
            self.dataChanged.emit(index, index)
            return True
        except (ValueError, TypeError):
            return False

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if role != Qt.DisplayRole:
            return None
        if orientation == Qt.Horizontal:
            return str(self._df.columns[section])
        return str(section + 1)

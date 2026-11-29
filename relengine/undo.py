"""撤销日志（undo log）与保存点。

设计要点：
- 每条物理行变更都先写 undo，再改 Table.rows；
- 保存点只是 undo 列表中的一个下标；
- 回滚到保存点 = 逆序回放该点之后的 undo，物理删除/恢复行；
- 事务提交后 undo 即丢弃。语句失败回滚到语句保存点，
  事务里更早语句的 undo 仍在，因此更早成功的语句不会被删掉。
"""


class UndoEntry:
    __slots__ = ("table", "key", "old_row", "existed")

    def __init__(self, table, key, old_row, existed):
        self.table = table        # Table 对象
        self.key = key            # 主键元组或堆键
        self.old_row = old_row    # 变更前整行（插入时为 None）
        self.existed = existed    # 变更前该行是否存在


class UndoLog:
    def __init__(self):
        self.entries = []

    def savepoint(self):
        return len(self.entries)

    def log_insert(self, table, key):
        self.entries.append(UndoEntry(table, key, None, False))

    def log_write(self, table, key, old_row, existed=True):
        self.entries.append(UndoEntry(table, key, dict(old_row), existed))

    def rollback_to(self, sp):
        """逆序回滚所有 sp 之后的条目，返回被回滚的条目数。"""
        count = len(self.entries) - sp
        for entry in reversed(self.entries[sp:]):
            tbl = entry.table
            if entry.existed:
                tbl.rows[entry.key] = entry.old_row
            else:
                tbl.rows.pop(entry.key, None)
        del self.entries[sp:]
        return count

    def clear(self):
        self.entries.clear()

    def entries_since(self, sp):
        return self.entries[sp:]


class SpaceMeter:
    """统计过渡记录子系统占用的逻辑空间。

    计量单位：
    - cells：保存的单元格数（行 × 列）
    - bytes：单元格值的估算字节（int/float 按 8，str 按字符数，None 按 0）
    另记录峰值：每次 register 后更新，release 后按当前存活量重算。
    """

    def __init__(self):
        self.live_cells = 0
        self.live_bytes = 0
        self.peak_cells = 0
        self.peak_bytes = 0
        self.allocations = []          # (cells, bytes)，按注册顺序
        self.total_cells_allocated = 0
        self.total_bytes_allocated = 0

    @staticmethod
    def cell_size(value):
        if value is None:
            return 0
        if isinstance(value, str):
            return len(value)
        if isinstance(value, bool):
            return 1
        if isinstance(value, int):
            return 8
        if isinstance(value, float):
            return 8
        return len(str(value))

    def register(self, cells, byte_size):
        self.live_cells += cells
        self.live_bytes += byte_size
        self.total_cells_allocated += cells
        self.total_bytes_allocated += byte_size
        self.allocations.append((cells, byte_size))
        if self.live_cells > self.peak_cells:
            self.peak_cells = self.live_cells
        if self.live_bytes > self.peak_bytes:
            self.peak_bytes = self.live_bytes

    def release(self, cells, byte_size):
        self.live_cells -= cells
        self.live_bytes -= byte_size

    def snapshot(self):
        return {
            "live_cells": self.live_cells,
            "live_bytes": self.live_bytes,
            "peak_cells": self.peak_cells,
            "peak_bytes": self.peak_bytes,
            "total_cells_allocated": self.total_cells_allocated,
            "total_bytes_allocated": self.total_bytes_allocated,
        }

    def reset(self):
        self.__init__()

"""小型 SQL 子集的词法分析器。

token 形如 (kind, value, pos)，kind 取值：
  KEYWORD / IDENT / NUMBER / STRING / PUNCT / EOF
关键字全部以大写规整；标识符保留原样（大小写敏感，与列名比较一致）。
"""

KEYWORDS = {
    "CREATE", "TABLE", "VIEW", "TRIGGER", "AFTER", "INSERT", "UPDATE", "DELETE",
    "ON", "REFERENCING", "OLD", "NEW", "TABLE", "AS", "BEGIN", "END", "RAISE",
    "IF", "EXISTS", "WHEN", "SELECT", "FROM", "WHERE", "GROUP", "BY", "HAVING",
    "ORDER", "INNER", "LEFT", "JOIN", "AND", "OR", "NOT", "NULL", "IS", "IN",
    "INSERT", "INTO", "VALUES", "SET", "PRIMARY", "KEY", "INT", "INTEGER",
    "TEXT", "REAL", "DROP", "DISTINCT", "COUNT", "SUM", "MIN", "MAX", "AVG",
    "CASE", "THEN", "ELSE", "END", "LIKE", "BETWEEN",
    "ORDER", "ASC", "DESC", "LIMIT",
    # 事务与说明性关键字
    "BEGIN", "COMMIT", "ROLLBACK", "TRANSACTION",
}

# 多字符操作符优先匹配
_MULTI = ("<=", ">=", "<>", "!=", "||")
_SINGLE = set("()*+-/,;.=<>" '"')


class Token:
    __slots__ = ("kind", "value", "pos")

    def __init__(self, kind, value, pos):
        self.kind = kind
        self.value = value
        self.pos = pos

    def __repr__(self):
        return f"Token({self.kind!r}, {self.value!r})"


def tokenize(sql: str):
    tokens = []
    i, n = 0, len(sql)
    while i < n:
        c = sql[i]
        if c.isspace():
            i += 1
            continue
        # 行注释 --
        if c == "-" and i + 1 < n and sql[i + 1] == "-":
            while i < n and sql[i] != "\n":
                i += 1
            continue
        # 字符串字面量（'' 转义）
        if c == "'":
            j = i + 1
            buf = []
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        buf.append("'")
                        j += 2
                        continue
                    break
                buf.append(sql[j])
                j += 1
            if j >= n:
                raise SyntaxError("字符串字面量未闭合")
            tokens.append(Token("STRING", "".join(buf), i))
            i = j + 1
            continue
        # 数字
        if c.isdigit() or (c == "." and i + 1 < n and sql[i + 1].isdigit()):
            j = i
            dot = False
            while j < n and (sql[j].isdigit() or sql[j] == "."):
                if sql[j] == ".":
                    if dot:
                        break
                    dot = True
                j += 1
            num = sql[i:j]
            tokens.append(Token("NUMBER", float(num) if dot else int(num), i))
            i = j
            continue
        # 标识符 / 关键字（支持 "quoted identifier"）
        if c == '"':
            j = i + 1
            while j < n and sql[j] != '"':
                j += 1
            if j >= n:
                raise SyntaxError("引号标识符未闭合")
            tokens.append(Token("IDENT", sql[i + 1:j], i))
            i = j + 1
            continue
        if c.isalpha() or c == "_":
            j = i + 1
            while j < n and (sql[j].isalnum() or sql[j] == "_"):
                j += 1
            word = sql[i:j]
            upper = word.upper()
            if upper in KEYWORDS:
                tokens.append(Token("KEYWORD", upper, i))
            else:
                tokens.append(Token("IDENT", word, i))
            i = j
            continue
        # 操作符
        two = sql[i:i + 2]
        if two in _MULTI:
            tokens.append(Token("PUNCT", two, i))
            i += 2
            continue
        if c in _SINGLE:
            tokens.append(Token("PUNCT", c, i))
            i += 1
            continue
        raise SyntaxError(f"无法识别的字符 {c!r}（位置 {i}）")
    tokens.append(Token("EOF", None, n))
    return tokens

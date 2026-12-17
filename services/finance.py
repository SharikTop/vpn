"""Read-only wallet analytics and separate owner-maintained cash journal.

Amounts are integer kopecks. Wallet purchases cannot identify funding origin;
never treat them (or historic deposit confirmations) as actual cash receipts.
"""
from datetime import datetime, timedelta
import re
from database import db

PERIODS = {"7": 7, "30": 30, "all": None}
KINDS = {"income", "expense"}
MAX_AMOUNT = 100_000_000  # 1 million RUB per manual entry
PAGE_SIZE = 8


async def init_finance():
    async with db.db_connection() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS finance_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                action_id TEXT NOT NULL UNIQUE,
                owner_id INTEGER NOT NULL,
                kind TEXT NOT NULL CHECK(kind IN ('income','expense')),
                amount INTEGER NOT NULL CHECK(amount > 0),
                note TEXT NOT NULL,
                created_at TEXT NOT NULL,
                voided_at TEXT,
                voided_by INTEGER
            )
        """)
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_finance_created ON finance_entries(created_at)")
        await conn.commit()


def parse_amount(value):
    """Exact decimal RUB -> kopecks; no float, exponent, signs or rounding."""
    if not re.fullmatch(r"[0-9]{1,7}(?:[.,][0-9]{1,2})?", value):
        raise ValueError("Сумма в рублях: например 300 или 300,50.")
    rub, _, fraction = value.replace(",", ".").partition(".")
    amount = int(rub)*100 + int(fraction.ljust(2, "0"))
    if not 0 < amount <= MAX_AMOUNT:
        raise ValueError("Сумма: от 0,01 до 1 000 000 ₽.")
    return amount


async def add_entry(owner_id, kind, amount, note, action_id):
    note = note.strip()
    if kind not in KINDS or type(amount) is not int or not 0 < amount <= MAX_AMOUNT:
        raise ValueError("Недопустимый вид операции или сумма.")
    if not note or len(note) > 160 or not note.isprintable():
        raise ValueError("Описание: от 1 до 160 печатных символов.")
    if not action_id:
        raise ValueError("Нет идентификатора операции.")
    async with db.db_connection() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        inserted = await conn.execute("""
            INSERT INTO finance_entries(action_id,owner_id,kind,amount,note,created_at)
            VALUES(?,?,?,?,?,?) ON CONFLICT(action_id) DO NOTHING
        """, (action_id,owner_id,kind,amount,note,db.get_current_time()))
        cur = await conn.execute("SELECT id,owner_id,kind,amount,note FROM finance_entries WHERE action_id=?", (action_id,))
        entry_id, owner, saved_kind, saved_amount, saved_note = await cur.fetchone()
        await cur.close()
        if (owner,saved_kind,saved_amount,saved_note) != (owner_id,kind,amount,note):
            raise ValueError("Повтор команды с другими данными. Отправь новую команду.")
        if inserted.rowcount == 1:
            await db.write_admin_audit(conn,owner_id,"finance_"+kind,str(entry_id),amount)
        await conn.commit()
        return entry_id


async def void_entry(owner_id, entry_id):
    """Correction, not a financial refund. Preserve the audit record."""
    async with db.db_connection() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        cur = await conn.execute("SELECT voided_at FROM finance_entries WHERE id=?", (entry_id,))
        row = await cur.fetchone()
        await cur.close()
        if row is None:
            raise ValueError("Запись не найдена.")
        if row[0] is not None:
            return False
        await conn.execute("UPDATE finance_entries SET voided_at=?,voided_by=? WHERE id=?",
                           (db.get_current_time(),owner_id,entry_id))
        await db.write_admin_audit(conn,owner_id,"finance_void",str(entry_id))
        await conn.commit()
        return True


async def _rows(conn, sql, args=()):
    async with conn.execute(sql, args) as cur:
        return await cur.fetchall()


async def summary(period="30"):
    if period not in PERIODS:
        raise ValueError("Период: 7, 30 или all.")
    now = db.get_current_time()
    days = PERIODS[period]
    since = (datetime.fromisoformat(now)-timedelta(days=days)).isoformat(timespec="seconds") if days else "0000"
    args = (since,now)
    async with db.db_connection() as conn:
        # Keep all figures from one read snapshot.
        await conn.execute("BEGIN")
        wallet = dict((kind, {"count":count,"sum":total}) for kind,count,total in await _rows(conn, """
            SELECT transaction_type,COUNT(*),COALESCE(SUM(amount),0)
            FROM transactions WHERE created_at>=? AND created_at<=?
            GROUP BY transaction_type
        """,args))
        cash = dict((kind, {"count":count,"sum":total}) for kind,count,total in await _rows(conn, """
            SELECT kind,COUNT(*),COALESCE(SUM(amount),0)
            FROM finance_entries WHERE voided_at IS NULL AND created_at>=? AND created_at<=?
            GROUP BY kind
        """,args))
        active = dict(await _rows(conn, """
            SELECT tariff_code,COUNT(*) FROM subscriptions
            WHERE status='active' AND expires_at>? GROUP BY tariff_code
        """,(now,)))
        paid_deposits = (await _rows(conn, """
            SELECT COUNT(*),COALESCE(SUM(amount),0)
            FROM deposits WHERE status='paid' AND paid_at>=? AND paid_at<=?
        """,args))[0]
        buyers = (await _rows(conn, """
            SELECT COUNT(DISTINCT telegram_id) FROM transactions
            WHERE transaction_type='purchase' AND created_at>=? AND created_at<=?
        """,args))[0][0]
        balance = (await _rows(conn,"SELECT COALESCE(SUM(balance),0) FROM users"))[0][0]
        pending = (await _rows(conn, """
            SELECT COUNT(*),COALESCE(SUM(amount),0) FROM deposits WHERE status='pending'
        """))[0]
        await conn.commit()
    return dict(wallet=wallet,cash=cash,active=active,paid_deposits=paid_deposits,
                buyers=buyers,balance=balance,pending=pending,period=period,now=now)


async def recent_entries(page=1):
    if type(page) is not int or not 1 <= page <= 1000000:
        raise ValueError("Недопустимая страница.")
    async with db.db_connection() as conn:
        await conn.execute("BEGIN")
        total = (await _rows(conn,"SELECT COUNT(*) FROM finance_entries"))[0][0]
        rows = await _rows(conn, """
            SELECT id,kind,amount,note,created_at,voided_at FROM finance_entries
            ORDER BY id DESC LIMIT ? OFFSET ?
        """,( (PAGE_SIZE, (page-1)*PAGE_SIZE) ))
        await conn.commit()
    return rows,total

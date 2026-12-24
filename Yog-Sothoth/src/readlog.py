import asyncio
import logging
import os
import re
import secrets
import shutil
import subprocess
import time
import unicodedata
import zipfile
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional
from urllib.parse import quote
from zoneinfo import ZoneInfo

import discord
from aiohttp import web
from discord import app_commands

logger = logging.getLogger("readlog")

JST = ZoneInfo("Asia/Tokyo")
UTC = ZoneInfo("UTC")
DISCORD_EPOCH = datetime(2015, 1, 1, tzinfo=UTC)

PORT = int(os.getenv("READLOG_PORT", "8080"))
TTL_SECONDS = int(os.getenv("READLOG_TTL", "1800"))
MAX_DOWNLOADS = int(os.getenv("READLOG_MAX_DOWNLOADS", "3"))
MAX_MESSAGES = int(os.getenv("READLOG_MAX_MESSAGES", "50000"))
MAX_ATTACHMENT_BYTES = int(os.getenv("READLOG_MAX_ATTACHMENT_MB", "25")) * 1024 * 1024
WORK_DIR = Path(os.getenv("READLOG_WORK_DIR", str(Path.home() / "readlog_tmp")))
MEMBER_CACHE_SECONDS = 300
# Discordに添付して返す上限（これを超えたらリンクで返す）。サーバーの上限は約10MB。
ATTACH_LIMIT_BYTES = int(os.getenv("READLOG_ATTACH_MB", "9")) * 1024 * 1024
CONF_PATH = Path(__file__).resolve().parent / "readlog.conf"


def load_conf() -> dict:
    """readlog.conf（key=value。#でコメント）を読む。コマンドごとに読むので、再起動なしで反映される。"""
    conf = {}
    try:
        for line in CONF_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            conf[k.strip()] = v.strip()
    except OSError:
        pass
    return conf


def public_url_base() -> str:
    """外部に公開するURL（Tailscale Funnelなど）。空なら、Tailscale内のアドレスを使う。"""
    return (os.getenv("READLOG_PUBLIC_URL") or load_conf().get("PUBLIC_URL") or "").rstrip("/")


class UserError(Exception):
    """使った人に、そのまま見せてよいエラー。"""


# ------------------------------------------------------------------
# 日付・範囲
# ------------------------------------------------------------------
DATE_HINT = "例：2026-12-01、12/1、昨日、7日前、月初"


def jst_today() -> date:
    return datetime.now(JST).date()


def day_start(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=JST)


def parse_flexible_date(text: str, today: Optional[date] = None) -> date:
    """ゆるい書き方の日付を読む。年がない日付（12/1）は、今日より未来なら去年として扱う。"""
    today = today or jst_today()
    t = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))
    bad = UserError(f"日付「{text.strip()}」を読み取れません。{DATE_HINT}")

    words = {"今日": 0, "きょう": 0, "昨日": 1, "きのう": 1, "一昨日": 2, "おととい": 2}
    if t in words:
        return today - timedelta(days=words[t])
    if t in ("月初", "今月初", "今月1日"):
        return today.replace(day=1)
    if t in ("先月初", "先月1日"):
        return (today.replace(day=1) - timedelta(days=1)).replace(day=1)

    m = re.fullmatch(r"(\d+)(?:日前|d)", t, re.I)
    if m:
        return today - timedelta(days=int(m.group(1)))
    m = re.fullmatch(r"(\d+)(?:週間前|w)", t, re.I)
    if m:
        return today - timedelta(weeks=int(m.group(1)))

    try:
        m = re.fullmatch(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?", t)
        if m:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        m = re.fullmatch(r"(\d{1,2})[-/.月](\d{1,2})日?", t)
        if m:
            d = date(today.year, int(m.group(1)), int(m.group(2)))
            return d if d <= today else d.replace(year=today.year - 1)
    except ValueError:
        raise bad
    raise bad


PERIODS = {
    "today": "今日",
    "yesterday": "昨日",
    "7d": "直近7日（今日を含む）",
    "30d": "直近30日（今日を含む）",
    "this_month": "今月",
    "last_month": "先月",
    "all": "全期間",
}


def period_range(key: str, today: date):
    """(開始日, 終了日の翌日 or None)。Noneは制限なし。"""
    if key == "today":
        return today, today + timedelta(days=1)
    if key == "yesterday":
        return today - timedelta(days=1), today
    if key == "7d":
        return today - timedelta(days=6), today + timedelta(days=1)
    if key == "30d":
        return today - timedelta(days=29), today + timedelta(days=1)
    if key == "this_month":
        first = today.replace(day=1)
        nxt = (first + timedelta(days=32)).replace(day=1)
        return first, nxt
    if key == "last_month":
        this_first = today.replace(day=1)
        return (this_first - timedelta(days=1)).replace(day=1), this_first
    return None, None


def parse_message_ref(text: str, name: str, target) -> int:
    t = text.strip()
    m = re.search(r"discord(?:app)?\.com/channels/\d+/(\d+)/(\d+)", t)
    if m:
        if int(m.group(1)) != target.id:
            raise UserError(f"{name}のリンクが、channelで指定したチャンネルのものではありません。")
        return int(m.group(2))
    if re.fullmatch(r"\d{15,25}", t):
        return int(t)
    raise UserError(f"{name}は、メッセージのリンク（メッセージを右クリック→リンクをコピー）かIDを入力してください。")


def resolve_range(period, start, end, after_message, before_message, target, today: Optional[date] = None):
    """(after, before, 表示用の説明) を返す。after/beforeは datetime か discord.Object か None。"""
    today = today or jst_today()
    groups = [bool(period), bool(start or end), bool(after_message or before_message)]
    if sum(groups) > 1:
        raise UserError("period、start/end、after_message/before_message は、いずれか1種類だけ指定してください。")

    if period:
        s, e = period_range(period, today)
        if s is None:
            return None, None, "全期間"
        return day_start(s), day_start(e), f"{PERIODS[period]}（{s}〜{e - timedelta(days=1)}）"

    if after_message or before_message:
        after = before = None
        parts = []
        if after_message:
            after = discord.Object(id=parse_message_ref(after_message, "after_message", target) - 1)  # そのメッセージを含む
            parts.append("指定したメッセージ以降")
        if before_message:
            before = discord.Object(id=parse_message_ref(before_message, "before_message", target) + 1)  # そのメッセージを含む
            parts.append("指定したメッセージまで")
        if after is not None and before is not None and after.id + 1 > before.id - 1:
            raise UserError("after_messageはbefore_messageより前のメッセージにしてください。")
        return after, before, "・".join(parts)

    if start or end:
        s = parse_flexible_date(start, today) if start else None
        e = parse_flexible_date(end, today) if end else None
        after = day_start(s) if s else None
        before = day_start(e + timedelta(days=1)) if e else None  # 終了日の当日を含める
        if after is not None and after < DISCORD_EPOCH:
            raise UserError("startは2015-01-01以降を指定してください。")
        if after is not None and before is not None and after >= before:
            raise UserError("startはend以前の日付にしてください。")
        label = f"{s or ''}〜{e or ''}" if (s and e) else (f"{s}以降" if s else f"{e}まで")
        return after, before, label

    return None, None, "全期間"


def date_suggestions(current: str, today: Optional[date] = None):
    """入力補完の候補。(表示名, 値=YYYY-MM-DD) のリスト。"""
    today = today or jst_today()
    out = []
    if current.strip():
        try:
            d = parse_flexible_date(current, today)
            out.append((f"{current.strip()} → {d}", str(d)))
        except UserError:
            pass
    first = today.replace(day=1)
    cands = [
        ("今日", today),
        ("昨日", today - timedelta(days=1)),
        ("3日前", today - timedelta(days=3)),
        ("7日前", today - timedelta(days=7)),
        ("14日前", today - timedelta(days=14)),
        ("30日前", today - timedelta(days=30)),
        ("月初", first),
        ("先月初", (first - timedelta(days=1)).replace(day=1)),
    ]
    for label, d in cands:
        name = f"{label}（{d}）"
        if str(d) not in [v for _, v in out]:
            out.append((name, str(d)))
    return out[:25]


# ------------------------------------------------------------------
# ダウンロードサーバー（Tailscale内だけ）
# ------------------------------------------------------------------
@dataclass
class Item:
    path: Path
    name: str
    expires: float
    downloads: int = 0


def find_tailscale_ip() -> Optional[str]:
    try:
        out = subprocess.run(
            ["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=5
        ).stdout.split()
        return out[0] if out else None
    except Exception:
        return None


class DownloadServer:
    def __init__(self):
        self.items: dict[str, Item] = {}
        self.runner: Optional[web.AppRunner] = None
        self.tailscale_ip: Optional[str] = None
        self._cleanup_task: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()

    async def ensure_started(self):
        async with self._lock:
            if self.runner is not None:
                return
            app = web.Application()
            app.router.add_get("/dl/{token}/{filename}", self._handle)
            runner = web.AppRunner(app)
            await runner.setup()
            # 127.0.0.1（Tailscale Funnelの転送先）と、TailscaleのIPだけで待ち受ける。LANには開けない。
            ts_ip = find_tailscale_ip()
            started = []
            for host in ["127.0.0.1"] + ([ts_ip] if ts_ip else []):
                try:
                    await web.TCPSite(runner, host, PORT).start()
                    started.append(host)
                except OSError as e:
                    logger.error("ダウンロードサーバーを %s:%s で起動できません: %s", host, PORT, e)
            if not started:
                await runner.cleanup()
                raise UserError("ダウンロード用のサーバーを起動できません。管理者に確認してください。")
            self.runner = runner
            self.tailscale_ip = ts_ip if ts_ip in started else None
            self._cleanup_task = asyncio.create_task(self._cleanup_loop())
            logger.info("ダウンロードサーバーを起動: %s ポート%s", started, PORT)

    def add(self, path: Path, name: str) -> tuple[str, float, bool]:
        """リンクを作る。(URL, 期限, 外部公開か) を返す。"""
        base = public_url_base()
        public = bool(base)
        if not base:
            if not self.tailscale_ip:
                raise UserError("ダウンロード用のアドレスが設定されていません。管理者に確認してください。")
            base = f"http://{self.tailscale_ip}:{PORT}"
        token = secrets.token_urlsafe(24)
        expires = time.time() + TTL_SECONDS
        self.items[token] = Item(path=path, name=name, expires=expires)
        return f"{base}/dl/{token}/{quote(name)}", expires, public

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        item = self.items.get(request.match_info["token"])
        if (
            item is None
            or item.expires <= time.time()
            or item.downloads >= MAX_DOWNLOADS
            or not item.path.exists()
        ):
            raise web.HTTPNotFound()
        if request.method == "GET":
            item.downloads += 1
            if item.downloads >= MAX_DOWNLOADS:
                # 回数の上限に達したら、配信中のものが終わるくらいの猶予を置いて、期限を早める
                item.expires = min(item.expires, time.time() + 300)
        return web.FileResponse(
            item.path,
            headers={
                "Content-Disposition": f"attachment; filename*=UTF-8''{quote(item.name)}",
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    def purge(self):
        now = time.time()
        for token, item in list(self.items.items()):
            if item.expires <= now:
                self.items.pop(token, None)
                try:
                    item.path.unlink(missing_ok=True)
                except OSError as e:
                    logger.warning("zipの削除に失敗: %s", e)

    async def _cleanup_loop(self):
        while True:
            await asyncio.sleep(60)
            try:
                self.purge()
            except Exception:
                logger.exception("期限切れのzipの削除でエラー")


server = DownloadServer()


# ------------------------------------------------------------------
# チャンネルの検索・権限
# ------------------------------------------------------------------
def can_read(target, member: discord.Member) -> bool:
    perms = target.permissions_for(member)
    return perms.view_channel and perms.read_message_history


class Resolver:
    def __init__(self, client: discord.Client):
        self.client = client
        self._members: dict[tuple[int, int], tuple[float, Optional[discord.Member]]] = {}

    async def member(self, guild: discord.Guild, user_id: int) -> Optional[discord.Member]:
        key = (guild.id, user_id)
        cached = self._members.get(key)
        if cached and time.time() - cached[0] < MEMBER_CACHE_SECONDS:
            return cached[1]
        try:
            m = await guild.fetch_member(user_id)
        except discord.NotFound:
            m = None
        except discord.HTTPException:
            m = None
        self._members[key] = (time.time(), m)
        return m

    async def accessible(self, user: discord.abc.User):
        """使った人が読める（botも読める）チャンネルと、アクティブなスレッド。"""
        result = []
        for guild in self.client.guilds:
            member = await self.member(guild, user.id)
            if member is None:
                continue
            for ch in guild.text_channels:
                if can_read(ch, member) and can_read(ch, guild.me):
                    result.append((guild, ch))
            # ボイスチャンネル（ステージ含む）に付いているテキストチャット
            for ch in (*guild.voice_channels, *guild.stage_channels):
                if can_read(ch, member) and can_read(ch, guild.me):
                    result.append((guild, ch))
            for th in guild.threads:
                if th.parent is not None and can_read(th, member) and can_read(th, guild.me):
                    result.append((guild, th))
        return result

    @staticmethod
    def label(guild: discord.Guild, target) -> str:
        if isinstance(target, discord.Thread):
            text = f"{guild.name} / #{target.parent.name} › {target.name}"
        elif isinstance(target, (discord.VoiceChannel, discord.StageChannel)):
            text = f"{guild.name} / 🔊 {target.name}"
        else:
            text = f"{guild.name} / #{target.name}"
        return text[:100]

    async def resolve(self, user: discord.abc.User, text: str):
        text = text.strip()
        if not text:
            raise UserError("channelを指定してください。")

        # IDまたはメンション・リンク
        m = re.fullmatch(r"<#(\d{15,25})>", text) or re.fullmatch(r"(\d{15,25})", text) \
            or re.search(r"discord(?:app)?\.com/channels/\d+/(\d{15,25})", text)
        if m:
            target = self.client.get_channel(int(m.group(1)))
            if target is None:
                try:
                    target = await self.client.fetch_channel(int(m.group(1)))
                except (discord.NotFound, discord.Forbidden):
                    target = None
            if not isinstance(target, (discord.TextChannel, discord.Thread, discord.VoiceChannel, discord.StageChannel)):
                raise UserError("指定されたチャンネルまたはスレッドが見つかりません。")
            return await self._checked(user, target)

        # 名前
        name = text.lstrip("#").strip().lower()
        accessible = await self.accessible(user)
        matches = [(g, t) for g, t in accessible if t.name.lower() == name]
        if not matches:
            for guild, ch in accessible:
                if not isinstance(ch, discord.TextChannel):
                    continue
                try:
                    async for th in ch.archived_threads(limit=None):
                        if th.name.lower() == name:
                            matches.append((guild, th))
                except discord.HTTPException:
                    continue
        if not matches:
            raise UserError(f"「{text}」に一致する、読めるチャンネルまたはスレッドが見つかりません。")
        if len(matches) > 1:
            lines = [f"- {self.label(g, t)}（ID: {t.id}）" for g, t in matches[:5]]
            raise UserError("同じ名前が複数あります。IDを入力するか、候補から選んでください。\n" + "\n".join(lines))
        guild, target = matches[0]
        return await self._checked(user, target)

    async def _checked(self, user, target):
        guild = target.guild
        member = await self.member(guild, user.id)
        if member is None:
            raise UserError("このサーバーのメンバーではないため、取得できません。")
        if not can_read(target, member):
            raise UserError("あなたにはこのチャンネルを読む権限がないため、取得できません。")
        if not can_read(target, guild.me):
            raise UserError("botにこのチャンネルを読む権限がないため、取得できません。")
        return guild, target


# ------------------------------------------------------------------
# Markdown・zip
# ------------------------------------------------------------------
def safe_filename(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip(" .")[:80]


async def write_message(f, message: discord.Message, asset_dir: Path, notes: list):
    timestamp = message.created_at.astimezone(JST).strftime("%Y-%m-%d %H:%M:%S")

    f.write("---\n\n")
    f.write(f"## {message.author.display_name}\n")
    f.write(f"> {timestamp}\n\n")

    # 返信
    if message.reference:
        replied = message.reference.resolved
        if replied is None and message.reference.message_id:
            try:
                replied = await message.channel.fetch_message(message.reference.message_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                replied = None
        if isinstance(replied, discord.Message):
            preview = replied.content.replace("\n", " ")
            if len(preview) > 80:
                preview = preview[:80] + "..."
            f.write("> **返信先**\n")
            f.write(f"> {replied.author.display_name}: {preview}\n\n")
        elif replied is not None:
            f.write("> **返信先:** *(元メッセージは削除されています)*\n\n")

    # 本文
    if message.content:
        f.write(message.content)
        f.write("\n\n")

    # 添付ファイル
    if message.attachments:
        f.write("### 添付ファイル\n")
        for attachment in message.attachments:
            fname = f"{message.id}_{safe_filename(attachment.filename) or 'file'}"
            if attachment.size > MAX_ATTACHMENT_BYTES:
                f.write(f"[{attachment.filename}（サイズが大きいため未保存）]({attachment.url})\n")
                notes.append(f"{attachment.filename}（{attachment.size // 1024 // 1024}MB）")
                continue
            try:
                await attachment.save(asset_dir / fname)
            except (discord.HTTPException, OSError) as e:
                logger.warning("添付ファイルの保存に失敗: %s", e)
                f.write(f"[{attachment.filename}（保存に失敗）]({attachment.url})\n")
                notes.append(f"{attachment.filename}（保存に失敗）")
                continue
            if attachment.content_type and attachment.content_type.startswith("image/"):
                f.write(f"![[assets/{fname}]]\n")
            else:
                f.write(f"[[assets/{fname}]]\n")
        f.write("\n")

    # スタンプ
    if message.stickers:
        f.write("**スタンプ:** ")
        f.write(", ".join(sticker.name for sticker in message.stickers))
        f.write("\n\n")

    # リアクション
    if message.reactions:
        reacts = [f"{r.emoji} ×{r.count}" for r in message.reactions]
        f.write("**リアクション:** ")
        f.write(" ".join(reacts))
        f.write("\n\n")

    # ダイス結果（botの埋め込み）
    if message.author.bot and message.embeds:
        for embed in message.embeds:
            data = embed.to_dict()
            f.write("### 🎲 ダイス結果\n\n")
            if "author" in data:
                f.write(f"**{data['author']['name']}**\n\n")
            if "fields" in data:
                for field in data["fields"]:
                    f.write(f"- **{field['name']}** {field['value']}\n")
            f.write("\n")

    # 埋め込み
    if not message.author.bot and message.embeds:
        f.write("### 埋め込み\n")
        for embed in message.embeds:
            f.write(f"**タイトル:** {embed.title}\n")
            f.write(f"**説明:** {embed.description}\n")
            f.write(f"**URL:** {embed.url}\n\n")


async def export_markdown(target, after, before, md_path: Path, asset_dir: Path):
    count = 0
    notes: list = []
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(f"# {target.name}\n\n")
        async for message in target.history(
            limit=None, after=after, before=before, oldest_first=True
        ):
            count += 1
            if count > MAX_MESSAGES:
                raise UserError(
                    f"メッセージが{MAX_MESSAGES}件を超えました。start/endで期間を絞ってください。"
                )
            await write_message(f, message, asset_dir, notes)
    return count, notes


def make_zip(src_dir: Path, zip_path: Path):
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(src_dir.rglob("*")):
            if p.is_file():
                z.write(p, p.relative_to(src_dir).as_posix())


async def build_zip(target, after, before):
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    job_id = secrets.token_hex(4)
    job_dir = WORK_DIR / f"job_{job_id}"
    asset_dir = job_dir / "assets"
    asset_dir.mkdir(parents=True)
    safe = safe_filename(target.name) or "log"
    try:
        count, notes = await export_markdown(target, after, before, job_dir / f"{safe}.md", asset_dir)
        if count == 0:
            return None, 0, notes, None
        stamp = datetime.now(JST).strftime("%Y%m%d-%H%M")
        zip_name = f"{safe}_{stamp}.zip"
        zip_path = WORK_DIR / f"{job_id}_{zip_name}"
        await asyncio.to_thread(make_zip, job_dir, zip_path)
        return zip_path, count, notes, zip_name
    finally:
        shutil.rmtree(job_dir, ignore_errors=True)


# ------------------------------------------------------------------
# スラッシュコマンド
# ------------------------------------------------------------------
def setup_readlog(client: discord.Client) -> app_commands.CommandTree:
    tree = app_commands.CommandTree(client)
    resolver = Resolver(client)
    busy = asyncio.Lock()

    @tree.command(
        name="readlog",
        description="チャンネルやスレッドの履歴を、Markdownと添付ファイルのzipにまとめて返します",
    )
    @app_commands.describe(
        channel="取得するチャンネル・スレッド（入力して絞り込み。アーカイブ済みのスレッドは名前かIDを入力）",
        period="期間をかんたんに選ぶ（start/end、メッセージ指定とは同時に使えません）",
        start="開始日（日本時間）。" + DATE_HINT,
        end="終了日（日本時間。この日を含む）。" + DATE_HINT,
        after_message="このメッセージ以降を取得（メッセージのリンクかID。そのメッセージを含む）",
        before_message="このメッセージまでを取得（メッセージのリンクかID。そのメッセージを含む）",
    )
    @app_commands.choices(
        period=[app_commands.Choice(name=v, value=k) for k, v in PERIODS.items()]
    )
    @app_commands.allowed_contexts(guilds=False, dms=True, private_channels=False)
    @app_commands.allowed_installs(guilds=True, users=False)
    async def readlog(
        interaction: discord.Interaction,
        channel: str,
        period: Optional[app_commands.Choice[str]] = None,
        start: Optional[str] = None,
        end: Optional[str] = None,
        after_message: Optional[str] = None,
        before_message: Optional[str] = None,
    ):
        await interaction.response.defer(thinking=True)
        if busy.locked():
            await _send(interaction, "別の取得を処理中です。しばらくしてからもう一度実行してください。")
            return
        async with busy:
            try:
                guild, target = await resolver.resolve(interaction.user, channel)
                after, before, range_label = resolve_range(
                    period.value if period else None, start, end, after_message, before_message, target
                )
                server.purge()
                zip_path, count, notes, zip_name = await build_zip(target, after, before)
                if zip_path is None:
                    await _send(interaction, "指定した範囲に、メッセージはありませんでした。")
                    return
                head = (
                    f"**{resolver.label(guild, target)}** のメッセージ {count}件をまとめました。\n"
                    f"期間：{range_label}"
                )
                tail = ""
                if notes:
                    shown = "、".join(notes[:5]) + (f" ほか{len(notes) - 5}件" if len(notes) > 5 else "")
                    tail = f"\n未保存の添付ファイル：{shown}"

                # 小さければ、そのまま添付して返す
                if zip_path.stat().st_size <= ATTACH_LIMIT_BYTES:
                    if await _send(interaction, head + tail, (zip_path, zip_name)):
                        zip_path.unlink(missing_ok=True)
                        return
                    logger.warning("添付に失敗したので、リンクで返します")

                # 大きければ（または添付に失敗したら）、ダウンロードリンクで返す
                await server.ensure_started()
                url, expires, public = server.add(zip_path, zip_name)
                until = datetime.fromtimestamp(expires, JST).strftime("%H:%M")
                if public:
                    note = "リンクを知っている人は誰でも開けます。他の人には共有しないでください。"
                else:
                    note = "Tailscaleに接続した端末だけで開けます。"
                await _send(
                    interaction,
                    f"{head}\n{url}\n有効期限：{until}まで（約{TTL_SECONDS // 60}分、{MAX_DOWNLOADS}回まで）。{note}{tail}",
                )
            except UserError as e:
                await _send(interaction, str(e))
            except Exception:
                logger.exception("/readlog でエラー")
                await _send(interaction, "エラーが発生しました。しばらくしてからもう一度試してください。")

    @readlog.autocomplete("channel")
    async def readlog_channel_autocomplete(interaction: discord.Interaction, current: str):
        try:
            items = await resolver.accessible(interaction.user)
        except Exception:
            logger.exception("autocompleteでエラー")
            return []
        needle = current.strip().lstrip("#").lower()
        choices = []
        for guild, target in items:
            label = resolver.label(guild, target)
            if needle and needle not in label.lower():
                continue
            choices.append(app_commands.Choice(name=label, value=str(target.id)))
            if len(choices) >= 25:
                break
        return choices

    @readlog.autocomplete("start")
    async def readlog_start_autocomplete(interaction: discord.Interaction, current: str):
        return [app_commands.Choice(name=n[:100], value=v) for n, v in date_suggestions(current)]

    @readlog.autocomplete("end")
    async def readlog_end_autocomplete(interaction: discord.Interaction, current: str):
        return [app_commands.Choice(name=n[:100], value=v) for n, v in date_suggestions(current)]

    @tree.error
    async def on_tree_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
        logger.error("コマンドでエラー: %r", error)

    async def _setup_hook():
        await tree.sync()
        WORK_DIR.mkdir(parents=True, exist_ok=True)
        for p in WORK_DIR.iterdir():  # 前回の残りを消す
            shutil.rmtree(p, ignore_errors=True) if p.is_dir() else p.unlink(missing_ok=True)
        try:
            await server.ensure_started()
        except UserError as e:
            logger.warning("起動時にサーバーを起動できませんでした（コマンド実行時に再試行します）: %s", e)

    client.setup_hook = _setup_hook
    return tree


async def _send(interaction: discord.Interaction, content: str, attach: Optional[tuple] = None) -> bool:
    """結果をDMに送る。送れたらTrue。attachは (パス, ファイル名)。"""
    for sender in (interaction.followup.send, interaction.user.send):
        try:
            kwargs = {"content": content}
            if attach:
                kwargs["file"] = discord.File(attach[0], filename=attach[1])
            await sender(**kwargs)
            return True
        except discord.HTTPException as e:
            logger.warning("送信に失敗（%s）: %s", getattr(sender, "__qualname__", sender), e)
    return False

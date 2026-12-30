from bs4 import BeautifulSoup
from markdownify import MarkdownConverter, markdownify as md
# os.chdir('/run/media/smart/M/Smart-P2P')
import base64
import os.path
from pprint import pprint
import re
from time import sleep
import traceback
import asyncio
import urllib.parse
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
import requests
from pymsgbox import alert
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity
from telegram.request import HTTPXRequest
from dotenv import load_dotenv
import os
os.chdir(os.path.dirname(os.path.abspath(__file__)))
from config import subject_to_delete, subject_to_delete_regex, body_to_delete, body_to_delete_regex, subject_to_forward, mails_to_delete, mails_to_delete_with_subject, mails_to_ignore, subject_to_ignore, mails_to_ignore_with_subject, domains_to_ignore
load_dotenv()

# Tee stdout/stderr to a daily-rotated bot.log (keeps 7 days) so every print
# and traceback survives past the live console.
import logging
import sys
from logging.handlers import TimedRotatingFileHandler

_log_handler = TimedRotatingFileHandler(
    'bot.log', when='midnight', backupCount=7, encoding='utf-8'
)
_log_handler.setFormatter(logging.Formatter('%(asctime)s %(message)s'))
_logger = logging.getLogger('bot')
_logger.setLevel(logging.INFO)
_logger.addHandler(_log_handler)


class _Tee:
    def __init__(self, stream):
        self.stream = stream
        self._buf = ''

    def write(self, data):
        self.stream.write(data)
        self._buf += data
        while '\n' in self._buf:
            line, self._buf = self._buf.split('\n', 1)
            if line.strip():
                _logger.info(line)

    def flush(self):
        self.stream.flush()


sys.stdout = _Tee(sys.stdout)
sys.stderr = _Tee(sys.stderr)

try:
    import custom
except ImportError:
    custom = None

# De-dup Telegram notifications: remember message ids already sent, so a mail
# re-marked UNREAD within the day is not notified again. Pruned to ~1 day to
# match the `is:unread newer_than:1d` query window, so the file stays small.
import time

NOTIFIED_FILE = 'notified.txt'


def _load_notified():
    seen = {}
    if os.path.exists(NOTIFIED_FILE):
        with open(NOTIFIED_FILE, encoding='utf-8') as f:
            for line in f:
                parts = line.strip().split('\t')
                if len(parts) == 2 and parts[1].isdigit():
                    seen[parts[0]] = int(parts[1])
    return seen


notified = _load_notified()


def _mark_notified(msg_id, internal_date_ms):
    """Record an id as notified (keyed by Gmail internalDate), prune entries
    older than a day, and rewrite the file."""
    notified[msg_id] = internal_date_ms
    cutoff = int(time.time() * 1000) - 24 * 60 * 60 * 1000
    for k in [k for k, v in notified.items() if v < cutoff]:
        del notified[k]
    with open(NOTIFIED_FILE, 'w', encoding='utf-8') as f:
        for k, v in notified.items():
            f.write(f'{k}\t{v}\n')


TELEGRAM_TOKEN = os.getenv('TELEGRAM_TOKEN')
TELEGRAM_CHAT_ID = os.getenv('TELEGRAM_CHAT_ID')
TELEGRAM_GROUP_CHAT_ID = os.getenv('TELEGRAM_GROUP_CHAT_ID')
TELEGRAM_OTP_GROUP_CHAT_ID = os.getenv('TELEGRAM_OTP_GROUP_CHAT_ID')

# Proxy for the Telegram Bot API (used when api.telegram.org is blocked).
# Set TELEGRAM_PROXY to e.g. socks5://host:port or http://host:port; falls
# back to bot_proxy.txt (host:port, assumed socks5). Leave unset to go direct.
TELEGRAM_PROXY = os.getenv('TELEGRAM_PROXY')
if not TELEGRAM_PROXY and os.path.exists('bot_proxy.txt'):
    _p = open('bot_proxy.txt').read().strip()
    if _p:
        TELEGRAM_PROXY = _p if '://' in _p else 'socks5://' + _p

def make_bot():
    if TELEGRAM_PROXY:
        return Bot(token=TELEGRAM_TOKEN, request=HTTPXRequest(proxy=TELEGRAM_PROXY))
    return Bot(token=TELEGRAM_TOKEN)


class _Converter(MarkdownConverter):
    # "_" for italic, so it can't run into the "**" of bold.
    def convert_em(self, el, text, parent_tags):
        words = text.strip()
        if not words or '_noformat' in parent_tags:      # empty, or inside code
            return text
        return text.replace(words, f'_{words}_', 1)

    convert_i = convert_em


def _html_to_md(html):
    """Convert a mail's HTML part to markdown that _to_entities can read without
    guessing: all literal text is backslash-escaped, so a bare markup character
    really is markup (bank mails are full of masked numbers like **1234)."""
    soup = BeautifulSoup(html, 'html.parser')
    # html.parser can nest whatever follows a <br/> or <img/> inside that tag,
    # where it would be lost. Lift it back out.
    for tag in soup(['br', 'hr', 'img']):
        for child in reversed(tag.contents[:]):
            tag.insert_after(child)
    # Drop logos, banners and tracking pixels (a link around one is then empty
    # and goes too), and <title>, which only repeats the subject.
    for tag in soup(['img', 'title']):
        tag.decompose()
    # Mail tables are page layout. markdownify squashes a table cell into one
    # line; as a <div> it keeps its paragraphs and lists.
    for tag in soup(['table', 'thead', 'tbody', 'tfoot', 'tr', 'td', 'th']):
        tag.name = 'div'
    for a in soup('a'):
        url = (a.get('href') or '').strip()
        if a.find_parent('a') or not re.match(r'https?://', url, re.I):
            a.unwrap()                       # nested, mailto:, tel:, #anchor -> text
        else:                                # drop title=, keep [text](url) parseable
            a.attrs = {'href': re.sub(r'[\s()\\]', lambda m: urllib.parse.quote(m[0]), url)}
    return _Converter(bullets='•', heading_style='atx', autolinks=False, escape_misc=True,
                      wrap=True, wrap_width=None).convert_soup(soup)


_STYLES = {'**': 'bold', '_': 'italic', '~~': 'strikethrough'}
_MARKUP = re.compile(
    # **bold** typed as text by the sender (Kaggle titles), not a masked number
    r'(?<![\w*])\\\*\\\*(?!\s|\\\*)(?=(?:(?!\\\*)[^\n])*?[^\W\d_])(?P<typed>[^\n]*?\S) ?\\\*\\\*(?![\w\\*])'
    r'|\\(?P<literal>[^\w\s]|_)'
    r'|```\n(?P<pre>.*?)(?:\n```|\Z)'
    r'|(?P<ticks>`+)(?P<code>.+?)(?P=ticks)'
    r'|\[(?P<label>(?:\\.|[^\]\\])+)\]\((?P<url>[^\s)]+)\)'
    r'|(?:^|(?<=^• ))#{1,6} (?P<heading>[^\n]+)'
    r'|(?P<style>\*\*|_|~~)', re.S | re.M)


def _to_entities(markup):
    """Turn _html_to_md output into (plain text, Telegram entities).

    Entities need no escaping, unlike MarkdownV2, so raw markdown can't show up
    in the message. Telegram still rejects a malformed link address; the plain
    text then goes out without formatting."""
    text, entities, opened, pos = '', [], {}, 0

    def add(kind, start, **extra):
        if text[start:].strip():
            entities.append(MessageEntity(kind, start, len(text) - start, **extra))

    for m in _MARKUP.finditer(markup):
        text += markup[pos:m.start()]
        pos, start = m.end(), len(text)
        if m['style']:
            if m['style'] in opened:
                add(_STYLES[m['style']], opened.pop(m['style']))
            else:
                opened[m['style']] = start
        elif m['literal']:
            text += m['literal']
        elif m['pre'] is not None:
            text += m['pre']
            add('pre', start)
        elif m['code']:
            text += m['code'].strip()
            add('code', start)
        else:
            inner, nested = _to_entities(' '.join((m['label'] or m['heading'] or m['typed']).split()))
            text += inner
            entities += MessageEntity.shift_entities(start, nested)
            if m['url']:
                add('text_link', start, url=m['url'])
            else:
                add('bold', start)
    text += markup[pos:]
    for style, start in opened.items():      # its closing mark was trimmed off
        add(_STYLES[style], start)
    return text, entities


# Markers that start a promo/legal e-mail footer; _clean_body cuts from the
# earliest one so the notification ends at the sign-off, not the boilerplate.
_FOOTER_MARKERS = (
    'get our app', 'download our app', 'download the app',
    'this emailer is addressed', 'this email was sent to',
    'disclaimer:', 'to unsubscribe', 'registered trademark',
    'registered logo/trademark', 'please do not reply',
    'computer generated', 'system generated',
    'all rights reserved', 'copyright ©',
)


def _trim_quote(text):
    """Cut a quoted reply chain so a thread notification shows only the latest
    message, not its whole history. Handles the Outlook From:/Sent:/To: header
    block, Gmail's "On <date> <name> wrote:" intro and "----- Original Message
    -----", and drops Outlook's "You don't often get email from ..." warning."""
    text = re.sub(r'(?im)^.*you don.?t often get email from .*$\n?', '', text)
    cut = len(text)
    for pat in (r'(?im)^\s*\\?-{2,}\s*original message\s*\\?-{2,}\s*$',
                r'(?im)^\s*on\b.{0,240}\bwrote:\s*$'):
        m = re.search(pat, text)
        if m and 40 < m.start() < cut:
            cut = m.start()
    for m in re.finditer(r'(?im)^>?\s*\*{0,2}from:\*{0,2}.*$', text):
        tail = text[m.start():m.start() + 400].lower()
        if ('sent:' in tail or 'subject:' in tail) and 40 < m.start() < cut:
            cut = m.start()
            break
    return text[:cut].rstrip()


def _clean_body(body, keep_markup=False):
    """Flatten the noise markdownify leaves from HTML-table layout mails.

    Marketing/alert mails are built as nested HTML tables, so markdownify
    renders them as pipe/dash markdown tables full of empty cells and giant
    tracking URLs. Split the cells back into plain lines, drop the table
    scaffolding, images (tracking pixels/logos) and link URLs (keep the link
    text), undo markdownify's backslash escaping and collapse blank lines.

    keep_markup is for _html_to_md output, which has no tables or images: links,
    styles and escapes stay for _to_entities, and code blocks keep their indent.
    """
    lines = []
    fenced = False
    for raw in body.split('\n'):
        if keep_markup and raw.strip() == '```':
            fenced = not fenced
        elif fenced:
            lines.append(raw)
            continue
        cells = [raw] if keep_markup else raw.split('|')
        for cell in cells:
            c = cell.strip()
            if not c or re.fullmatch(r':?-{2,}:?', c):   # empty cell / table rule
                continue
            if c.lower() == 'untitled document':         # markdownify <title> junk
                continue
            lines.append(c)
    text = '\n'.join(lines)
    if not keep_markup:
        text = re.sub(r'!\[[^\]]*\]\([^)]*\)', '', text)                  # images
        text = re.sub(r'\[([^\]]+)\]\(\s*https?://[^)]+\)', r'\1', text)  # [text](url) -> text
        text = re.sub(r'\\([^\w\s]|_)', r'\1', text)                      # undo md escaping (incl. \_)
    text = _trim_quote(text)                                          # drop quoted reply chain
    # Cut the trailing promo/legal footer (app & social links, disclaimer,
    # unsubscribe) from the earliest footer marker, keeping the sign-off.
    low = text.lower()
    cut = len(text)
    for mk in _FOOTER_MARKERS:
        i = low.find(mk)
        if i > 40:
            nl = text.rfind('\n', 0, i)
            start = nl + 1 if nl != -1 else i
            if start < cut:
                cut = start
    text = text[:cut]
    text = re.sub(r'[ \t]+\n', '\n', text)
    text = re.sub(r'\n{2,}', '\n', text).strip()
    return text


async def send_telegram_message(from_address, subject, body, chat_id=TELEGRAM_CHAT_ID, to_address=None, buttons=None, gmail_url=None, entities=()):
    bot = make_bot()
    header = f'📧 {from_address}'
    # Show the recipient when the mail was sent to an alias rather than
    # straight to the bot's own mailbox.
    if to_address and 'smartmanoj42857@gmail.com' not in to_address.lower():
        header += f'\n➡️ {to_address}'
    head = f'{header}\n{subject}\n\n'
    entities = list(entities)
    # Show the whole mail up to Telegram's limit of 4096 visible characters
    # (link URLs don't count). Only a longer body is trimmed to fit and collapsed
    # into an expandable blockquote (native show more / show less); the Read more
    # button covers the overflow.
    truncated = len(head) + len(body) > 4096
    if truncated:
        head = head[:-1]
        body = body[:4096 - len(head)].rstrip()
        entities = [MessageEntity(e.type, e.offset, min(e.length, len(body) - e.offset), url=e.url)
                    for e in entities if e.offset < len(body)]
        entities.append(MessageEntity('expandable_blockquote', 0, len(body)))
    text = head + body
    # Telegram counts entity offsets in UTF-16 units (an emoji is two).
    entities = MessageEntity.shift_entities(head, MessageEntity.adjust_message_entities_to_utf_16(body, entities))
    # Action buttons (one per row): caller-supplied ones (Open discussion,
    # Unsubscribe, ...) plus a jump to the original mail in Gmail. The bot is
    # send-only, so only URL buttons work; Gmail is where replies and every
    # other action live. Labelled "Read more" when the body was trimmed to fit.
    actions = list(buttons or [])
    if gmail_url:
        actions.append(('📧 Read more' if truncated else '📧 Open in Gmail', gmail_url))
    reply_markup = (InlineKeyboardMarkup([[InlineKeyboardButton(label, url=url)] for label, url in actions])
                    if actions else None)
    try:
        et = text.lower()
        if re.search(r'(?s)\botp\b.{0,20}\b\d{4,8}\b|\b\d{4,8}\b.{0,20}\botp\b', et) and not 'jana' in et:
            await bot.send_message(chat_id=TELEGRAM_OTP_GROUP_CHAT_ID, text=text, entities=entities, reply_markup=reply_markup)
        await bot.send_message(chat_id=chat_id, text=text, entities=entities, reply_markup=reply_markup)
    except Exception as e:
        print(e)
        await bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup)

# asyncio.run(send_telegram_message('test', 'test', 'test'))
# send_message('test', 'test', 'test');exit()
q = "is:unread "


creds = None
# The file token.json stores the user's access and refresh tokens, and is
# created automatically when the authorization flow completes for the first
# time.
SCOPES = ["https://mail.google.com/"]

if os.path.exists("token.json"):
    creds = Credentials.from_authorized_user_file("token.json", SCOPES)
# If there are no (valid) credentials available, let the user log in.
if not creds or not creds.valid:
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
    else:
        flow = InstalledAppFlow.from_client_secrets_file("cs.json", SCOPES)
        creds = flow.run_local_server(port=0)
    # Save the credentials for the next run
    with open("token.json", "w") as token:
        token.write(creds.to_json())
service = build("gmail", "v1", credentials=creds)


def parse_header(header, name):
    for i in header:
        if i["name"] == name:
            return i["value"]


# last_processed_mail_id = '184423289dcbea8d'
def _decode_part(body):
    data = body.get("data")
    if not data:
        return None
    return base64.urlsafe_b64decode(data.encode("ASCII")).decode("utf-8", "replace")


def _find_text(part):
    """Walk the MIME tree and return (first text/plain, first text/html).

    multipart/alternative holds the same message in several formats, so we
    pick ONE downstream instead of concatenating them (which duplicated the
    body)."""
    plain = html = None
    mime = part.get("mimeType", "")
    if mime == "text/plain":
        plain = _decode_part(part.get("body", {}))
    elif mime == "text/html":
        html = _decode_part(part.get("body", {}))
    for child in part.get("parts", []) or []:
        cp, ch = _find_text(child)
        if plain is None:
            plain = cp
        if html is None:
            html = ch
    return plain, html


def parse_msg(msg):
    payload = msg.get("payload", {})
    # Single-part message: the whole body is on the payload itself.
    whole = _decode_part(payload.get("body", {}))
    if whole is not None:
        return whole.split('Message ID:')[0]
    # Multipart: prefer text/plain, fall back to text/html. Never both.
    plain, html = _find_text(payload)
    text = plain or html
    if text:
        return text.split('Message ID:')[0]
    return msg.get("snippet")

if 0:
    mid = '1940abe95af7f332'
    msg = service.users().messages().get(userId="me", id=mid).execute()
    body = parse_msg(msg)
    print(body)
    # exit()
q='is:unread newer_than:1d'
def get_mail():
    results = (
        service.users()
        .messages()
        .list(
            userId="me",
            q=q,
        )
        .execute()
    )
    messages = results.get("messages", [])
    for message in messages[::-1]:
        print(message['id'])
        msg = service.users().messages().get(userId="me", id=message["id"]).execute()
        # check from is noreply@github.com
        subject = parse_header(msg["payload"]["headers"], "Subject")
        from_address = parse_header(msg["payload"]["headers"], "From")
        to_address = parse_header(msg["payload"]["headers"], "To")
        body = parse_msg(msg)
        from bs4 import BeautifulSoup
        forward_mail = any(s in subject for s in subject_to_forward)
        # body = BeautifulSoup(body, 'html.parser').get_text()
        body = md(body)
        body = body.encode('utf-8', 'replace').decode('utf-8')
        with open('body.txt', 'w') as f:
            f.write(body)
        if custom:
            handled = custom.process(from_address, subject, body, msg, service)
            if handled:
                print('custom handled:', handled)
        forward_mail = False
        if forward_mail:
            print('forwarding', subject)
            asyncio.run(send_telegram_message('', subject, '', chat_id=TELEGRAM_GROUP_CHAT_ID))
        to_delete_with_subject = any(from_address== i[0] and i[1] in subject for i in mails_to_delete_with_subject)
        to_delete = any(from_address in i for i in mails_to_delete)
        subject_to_delete_condition = any(s in subject for s in subject_to_delete)
        print(subject_to_delete_condition, '@')
        if subject_to_delete_condition or any(re.match(r, subject) for r in subject_to_delete_regex) or any(s in body for s in body_to_delete) or any(re.match(r, body) for r in body_to_delete_regex) or to_delete_with_subject or to_delete:
            # delete the mail
            service.users().messages().delete(userId="me", id=message["id"]).execute()
        else:
            print(f'{from_address = }\n{subject = }\n{body = }')
            print('==')
            # Flatten HTML-table layout noise and collapse blank lines.
            body = _clean_body(body)
            print(body)
            # "Read more" opens the full email in Gmail if the body overflows
            # Telegram's limit (rfc822msgid search, pinned to the bot's mailbox
            # via authuser so it resolves regardless of account index).
            gmail_url = None
            msgid = next((h['value'] for h in msg['payload']['headers']
                          if h['name'].lower() == 'message-id'), None)
            if msgid:
                query = 'rfc822msgid:' + msgid.strip().strip('<>')
                gmail_url = (
                    'https://mail.google.com/mail/?authuser='
                    + urllib.parse.quote('smartmanoj42857@gmail.com', safe='')
                    + '#search/' + urllib.parse.quote(query, safe=''))
            # Action buttons shown under the notification.
            buttons = []
            is_kaggle = 'kaggle-noreply@google.com' in from_address
            # For Kaggle, a button opens the discussion page (the URL is in the
            # HTML part as a notification targetUrl).
            if is_kaggle:
                _, html = _find_text(msg['payload'])
                for t in re.findall(r'targetUrl=([^&"\'<>]+)', html or ''):
                    dec = urllib.parse.unquote(t)
                    if '/discussion/' in dec:
                        buttons.append(('🔗 Open discussion', 'https://www.kaggle.com' + dec))
                        break
            # Unsubscribe button from the List-Unsubscribe header (https link),
            # except for Kaggle (keep that subscription).
            if not is_kaggle:
                list_unsub = next((h['value'] for h in msg['payload']['headers']
                                   if h['name'].lower() == 'list-unsubscribe'), '')
                unsub = re.search(r'<(https?://[^>]+)>', list_unsub or '')
                if unsub:
                    buttons.append(('🚫 Unsubscribe', unsub.group(1)))
            with open('ignore.txt', 'r') as f:
                ignore_text = f.read()
            if not forward_mail and not ignore_text in body and not any(i in from_address for i in mails_to_ignore) and not any(i.lower() in subject.lower() for i in subject_to_ignore) and not any(snd in from_address and sub.lower() in subject.lower() for snd, sub in mails_to_ignore_with_subject) and not any(i in from_address for i in domains_to_ignore):
                if message["id"] in notified:
                    print('skip: already notified', message["id"])
                else:
                    # Display body: prefer the HTML part, which has the real links
                    # and formatting. The logic above (custom/delete/ignore)
                    # still runs on the plain `body`.
                    _, _html_disp = _find_text(msg['payload'])
                    disp, entities = body, ()
                    if _html_disp:
                        disp, entities = _to_entities(_clean_body(_html_to_md(_html_disp), keep_markup=True))
                    asyncio.run(send_telegram_message(from_address, subject, disp, to_address=to_address, buttons=buttons, gmail_url=gmail_url, entities=entities))
                    _mark_notified(message["id"], int(msg.get('internalDate', '0')))
            # print(a)
            service.users().messages().modify(
            userId="me", id=message["id"], body={"removeLabelIds": ["UNREAD"]}
        ).execute()

if __name__ == '__main__':
    while True:
        try:
            get_mail()
            print('Sleeping for 60 seconds')
            sleep(60)
        except Exception as e:
            print(e)
            traceback.print_exc()
            alert('Error', str(e))
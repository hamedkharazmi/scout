"""Server-managed owners and revocable, least-privilege editorial access."""

import re
import time
from contextvars import ContextVar

from .control import transaction
from .source_permissions import ELIGIBLE_INPUT

role_context = ContextVar("bot_role", default="owner")
owner_context = ContextVar("bot_owners", default=frozenset())
TEAM_INPUT = (
    "(i.provenance='independent_fixture' "
    "OR (i.provenance='authorized_feed' AND json_valid(i.text) "
    "AND json_extract(i.text,'$.attribution.license')='official_announcement')) "
    f"AND {ELIGIBLE_INPUT}"
)


class Team:
    def __init__(self, db):
        self.db = db

    def initialize(self):
        self.db.execute("""CREATE TABLE IF NOT EXISTS bot_team (
            user_id INTEGER PRIMARY KEY, role TEXT NOT NULL CHECK(role IN ('admin','editor')),
            alerts_since REAL)""")

    def role(self, user, owners):
        if user in owners:
            return 'owner'
        row = self.db.execute('SELECT role FROM bot_team WHERE user_id=?', (user,)).fetchone()
        return row[0] if row and row[0] in ('admin', 'editor') else None

    def members(self):
        return self.db.execute('SELECT user_id,role,alerts_since FROM bot_team ORDER BY user_id').fetchall()

    def admins(self):
        if not self.db.execute("SELECT 1 FROM sqlite_schema WHERE name='bot_team'").fetchone():
            return frozenset()
        return frozenset(row[0] for row in self.db.execute("SELECT user_id FROM bot_team WHERE role='admin'"))

    def change(self, user, role, owners, *, existing=False):
        if user in owners or not 0 < user < 2**63 or role not in ('admin', 'editor', 'remove'):
            raise ValueError
        with transaction(self.db):
            if role == 'remove':
                self.db.execute('DELETE FROM bot_team WHERE user_id=?', (user,))
                self.db.execute("UPDATE recommendation_outbox SET status='skipped',finished_at=? WHERE user_id=? AND status='pending'", (time.time(), user))
            elif existing:
                if not self.db.execute('UPDATE bot_team SET role=? WHERE user_id=?', (role, user)).rowcount:
                    raise ValueError
            else:
                self.db.execute('INSERT INTO bot_team(user_id,role) VALUES (?,?) ON CONFLICT(user_id) DO UPDATE SET role=excluded.role', (user, role))

    def subscribe(self, user, enabled):
        with transaction(self.db):
            self.db.execute('UPDATE bot_team SET alerts_since=CASE WHEN ? THEN coalesce(alerts_since,?) ELSE NULL END WHERE user_id=?', (enabled, time.time(), user))
            if not enabled:
                self.db.execute("UPDATE recommendation_outbox SET status='skipped',finished_at=? WHERE user_id=? AND status='pending'", (time.time(), user))

    def subscribed(self, user):
        return self.db.execute('SELECT 1 FROM bot_team WHERE user_id=? AND alerts_since IS NOT NULL', (user,)).fetchone() is not None

    def share(self, owners):
        # Only fan out recommendations actually delivered through the owner's scoped gate.
        # New subscriptions do not replay historical alerts. No extra research is dispatched.
        with transaction(self.db):
            for owner in owners:
                self.db.execute(f"""INSERT INTO recommendation_outbox(user_id,input_id,job_id,created_at)
                    SELECT t.user_id,o.input_id,o.job_id,? FROM bot_team t
                    JOIN recommendation_outbox o ON o.user_id=? AND o.status='sent' AND o.finished_at>=t.alerts_since
                    JOIN editorial_inputs i ON i.id=o.input_id
                    WHERE {TEAM_INPUT}
                    ON CONFLICT(user_id,input_id) DO NOTHING""", (time.time(), owner))

    def eligible(self, kind, identifier):
        if not 0 < identifier < 2**63:
            return False
        join = 'JOIN investigation_jobs j ON j.editorial_id=e.id' if kind == 'report' else ''
        key = 'j.id' if kind == 'report' else 'e.id'
        return self.db.execute(f"SELECT 1 FROM editorial_jobs e JOIN editorial_inputs i ON i.id=e.input_id {join} WHERE {key}=? AND {TEAM_INPUT}", (identifier,)).fetchone() is not None


def operator():
    return role_context.get() in ("owner", "admin")


def team_action(action):
    return action == "team" or action.startswith(("team:", "team_new:")) or action == "input:team_member"


def permitted(role, action):
    if role == 'owner':
        return True
    if role == 'admin':
        return not team_action(action)
    if role != 'editor':
        return False
    if re.fullmatch(r'posts:(X|Telegram|News):[0-9]{1,18}:(en|fa)|tgbody:[0-9]+:(en|fa)', action):
        return True
    if re.fullmatch(r'ideas:(all|X|Telegram):[0-9]{1,5}|investigation:list:done:[0-9]{1,5}|inspect:[0-9]{1,18}:(X|Telegram):(en|fa)|inspect_claim:[0-9]{1,18}:[0-9]{1,5}:(X|Telegram):(en|fa)', action):
        return True
    if re.fullmatch(r'x_drafts:[0-9]{1,5}|x_local:[0-9]{1,18}|input:x_edit:[0-9]{1,18}:[0-9]{1,18}',action):
        return True
    if action in {'input:x_new','input:add_lead','input:quick_idea','input:open_candidate'}:
        return True
    if action in {'home','desk','ready:X','ready:Telegram','ready:News','shortlist','settings','language','language:en','language:fa','guide','draft_help','add_idea','candidate_help','recommendations','recommendations:on','recommendations:off','investigation:list:done','x_leads','reports_home','myid'}:
        return True
    if role == 'editor' and re.fullmatch(r'(?:candidate|investigation):decision:[0-9]+:(?:approve|reject)', action):
        return False
    if re.fullmatch(r'(card|brief|original|backpost):[0-9]+(?::(?:en|fa))?|candidate:[0-9]+|investigation:(?:report|progress):[0-9]+|investigation:claim:[0-9]+:[0-9]+|feedback:(?:candidate|investigation):[0-9]+|(?:candidate|investigation):decision:[0-9]+:[a-z_]+', action):
        return True
    return False


def target(action):
    parts = action.split(':')
    if parts[0] == 'input':
        if len(parts) >= 3 and parts[1] in {'ask','edit','manual','evidence','ready_ref_img'}:
            return 'report', int(parts[2])
        if len(parts) == 5 and parts[1] == 'note':
            return ('candidate' if parts[2] == 'candidate' else 'report'), int(parts[3])
        return None
    if parts[0] in {'sched_pick', 'sched_set', 'sched_next', 'sched_slot'} and len(parts) >= 3 and parts[1] == 'ready':
        return 'report', int(parts[2])
    if parts[0] == 'post_more' and len(parts) == 4:
        return 'report', int(parts[2])
    if parts[0] in {'editorial','move'} and len(parts) >= 3:
        if parts[0] == 'move' or parts[1] == 'retry':
            return ('report' if parts[0] == 'move' else 'candidate'), int(parts[2])
    if parts[0] == 'posts' and len(parts) == 4:
        return ('report', int(parts[2])) if int(parts[2]) else None
    if parts[0] in {'card','brief','original','backpost','translate','inspect','inspect_claim',
                    'tgbody','previewtg','sendtg','previewx','publication','revise','versions','evidence_add',
                    'image_page','image_make','image_view','image_auto'} and len(parts)>1:
        return 'report', int(parts[1])
    if parts[0] in {'candidate','check','quick_draft_tg'} and len(parts)>1:
        return 'candidate', int(parts[2] if parts[1]=='decision' else parts[1])
    if parts[0] in {'investigation','feedback','feedback_note'} and len(parts)>2 and parts[1] not in {'list','toggle'}:
        return ('candidate' if parts[1]=='candidate' else 'report'), int(parts[2])
    return None

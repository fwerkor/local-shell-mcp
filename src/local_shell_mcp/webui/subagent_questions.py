"""Durable question/answer exchange with a subagent's immediate parent."""
from __future__ import annotations

import copy
import hashlib
import json
import time
from dataclasses import dataclass

from .agent_runtime import AgentSuspended
from .ask_user_tools import ASK_USER_TOOLS, resolve_ask_user_question_resume


@dataclass(frozen=True)
class ParentQuestionRoute:
    run_id: str
    namespace: str
    agent_id: str
    call_id: str
    arguments: dict
    task_id: str | None = None


class ParentQuestionPending(AgentSuspended):
    def __init__(self, question: dict):
        super().__init__('Subagent is waiting for its parent')
        self.question = question


def parent_ask_tools() -> list[dict]:
    tools = copy.deepcopy(ASK_USER_TOOLS)
    tools[0]['function']['description'] = (
        'Ask your immediate parent agent one to four related clarifying questions. '
        'Your execution pauses until the parent answers; the parent may ask its own '
        'parent or the user if needed. Never call this in parallel with other tools. '
        'Use stable unique question IDs and ask only when genuinely blocked.'
    )
    return tools


def answer_tools() -> list[dict]:
    return [{'type': 'function', 'function': {
        'name': 'answer_subagent_question',
        'description': ('Answer a question returned by your immediate subagent. Use the question_id '
                        'from the subagent result or background task poll. Answer using your own '
                        'context and tools; if necessary, ask your parent or the user first. '
                        'The suspended child continues from its checkpoint. For batch questions '
                        'provide answers keyed by question ID; for a single legacy question use answer.'),
        'parameters': {'type': 'object', 'properties': {
            'question_id': {'type': 'string'},
            'answer': {'type': 'string'},
            'answers': {'type': 'object', 'additionalProperties': {'type': 'string'}},
        }, 'required': ['question_id']},
    }}]


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def public_question(row) -> dict:
    payload = json.loads(row['payload'])
    questions = {'questions': payload['questions']} if 'questions' in payload else {'question': payload['question']}
    return {'status': 'question', 'question_id': row['id'], **questions,
            **({'background_task_id': row['task_id']} if row['task_id'] else {}),
            'message': 'Your subagent needs clarification. Use answer_subagent_question to resume it.'}


def request_question(database, owner, conversation_id, run_id, namespace, checkpoint_id,
                     route: ParentQuestionRoute, payload: dict) -> str:
    """Save the question before returning control; replay consumes the same answer."""
    identity = 'sq_' + hashlib.sha256(_json([
        run_id, namespace, checkpoint_id, payload['tool_call_id'],
    ]).encode()).hexdigest()
    with database.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('INSERT OR IGNORE INTO subagent_questions '
                   '(id,owner,conversation_id,parent_run_id,parent_namespace,parent_agent_id,'
                   'parent_call_id,parent_arguments,child_run_id,task_id,payload,created_at) '
                   'VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                   (identity, owner, conversation_id, route.run_id, route.namespace,
                    route.agent_id, route.call_id, _json(route.arguments), run_id, route.task_id,
                    _json(payload), int(time.time() * 1000)))
        row = db.execute('SELECT * FROM subagent_questions WHERE id=? AND owner=?',
                         (identity, owner)).fetchone()
        if row is None or row['payload'] != _json(payload):
            raise RuntimeError('Subagent question replay mismatch')
        if row['answer'] is not None:
            return row['answer']
        if route.task_id:
            db.execute("UPDATE subagent_wakeups SET next_attempt_at=NULL WHERE task_id=? AND status='pending'",
                       (route.task_id,))
        raise_pending = public_question(row)
    raise ParentQuestionPending(raise_pending)


def pending_questions(db, task_id: str, *, parent_run_id=None, parent_namespace=None, parent_agent_id=None):
    rows = db.execute('SELECT q.*,r.conversation_id AS parent_conversation FROM subagent_questions q '
                      'JOIN runs r ON r.id=q.parent_run_id WHERE q.task_id=? AND q.answer IS NULL '
                      'ORDER BY q.created_at,q.id',
                      (task_id,)).fetchall()
    return [public_question(row) for row in rows if parent_run_id is None or
            _parent_matches(db, row, parent_run_id, parent_namespace, parent_agent_id)]


def _parent_matches(db, row, run_id, namespace, agent_id):
    if row['parent_agent_id'] != agent_id or row['parent_namespace'] != namespace:
        return False
    # Only root background parents can answer across turns (including wakeups).
    if row['parent_run_id'] == run_id:
        return True
    if not row['task_id'] or namespace or row['parent_conversation'] != row['conversation_id']:
        return False
    return db.execute('SELECT 1 FROM runs WHERE id=? AND conversation_id=?',
                      (run_id, row['conversation_id'])).fetchone() is not None


def answer_question(database, owner, conversation_id, run_id, namespace, agent_id, args):
    """Only the immediate parent's scope can supply an immutable, validated answer."""
    question_id = args.get('question_id')
    if not isinstance(question_id, str):
        return None, 'A question_id is required.'
    with database.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT q.*,r.conversation_id AS parent_conversation FROM subagent_questions q '
                         'JOIN runs r ON r.id=q.parent_run_id WHERE q.id=? AND q.owner=? AND q.conversation_id=?',
                         (question_id, owner, conversation_id)).fetchone()
        if row is None or not _parent_matches(db, row, run_id, namespace, agent_id):
            return None, 'Question not found in your subagent scope.'
        result = resolve_ask_user_question_resume(json.loads(row['payload']), args)
        if 'error' in result:
            return None, result['error']
        answer = _json(result['resumeValue'])
        if row['answer'] is not None:
            if row['answer'] != answer:
                return None, 'Question was already answered differently.'
            return dict(row), None
        if row['task_id']:
            task = db.execute('SELECT status,cancel_requested FROM subagent_tasks WHERE id=?',
                              (row['task_id'],)).fetchone()
            if task is None or task['status'] != 'running' or task['cancel_requested']:
                return None, 'Subagent task is no longer running.'
        db.execute('UPDATE subagent_questions SET answer=? WHERE id=? AND answer IS NULL',
                   (answer, question_id))
        return dict(row), None

"""Real HTTP/SSE summarizer, durable resume and original React continuation."""
from __future__ import annotations

import asyncio
import socket

import httpx
import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from local_shell_mcp.main import _with_oauth_routes
from local_shell_mcp.settings import get_settings
from local_shell_mcp.sqlite_store import shared_database
from local_shell_mcp.webui.generations import GenerationStore
from local_shell_mcp.webui.storage import WorkspaceRepository


def _port():
    with socket.socket() as connection:
        connection.bind(('127.0.0.1', 0))
        return connection.getsockname()[1]


@pytest.mark.parametrize('fail_first', [False, True])
@pytest.mark.asyncio
async def test_compaction_with_actual_openai_sse_and_browser_continue(tmp_path, monkeypatch, fail_first):
    """No summary is fabricated: model response crosses a real loopback HTTP port."""
    playwright = pytest.importorskip('playwright.async_api')
    model_port = _port()
    server_port = _port()
    monkeypatch.setenv('LOCAL_SHELL_MCP_WORKSPACE_ROOT', str(tmp_path))
    monkeypatch.setenv('LOCAL_SHELL_MCP_STATE_DIR', str(tmp_path / '.local-shell-mcp'))
    monkeypatch.setenv('LOCAL_SHELL_MCP_AUTH_MODE', 'none')
    monkeypatch.setenv('LOCAL_SHELL_MCP_UI_ENABLED', 'true')
    monkeypatch.setenv('LOCAL_SHELL_MCP_REMOTE_ENABLED', 'false')
    monkeypatch.setenv('LOCAL_SHELL_MCP_MODEL_BASE_URL', f'http://127.0.0.1:{model_port}/v1')
    monkeypatch.setenv('LOCAL_SHELL_MCP_MODEL_API_KEY', 'test-private-key')
    monkeypatch.setenv('LOCAL_SHELL_MCP_MODEL', 'mock-test-model')
    get_settings.cache_clear()

    received = []
    release_summary = asyncio.Event()

    async def model_response(request):
        body = await request.json()
        received.append(body)
        assert request.headers.get('authorization') == 'Bearer test-private-key'
        assert body['model'] == 'mock-test-model'
        is_summary = 'checkpoint' in body['messages'][-1]['content'].lower()
        if is_summary and fail_first and len(received) == 1:
            await release_summary.wait()
            return JSONResponse({'error': {'type': 'RegionError',
                'message': 'This model is not available in your country'}}, status_code=403)
        answer = ('## Checkpoint\n## Goal\nKeep context from earlier exchanges.'
                  if is_summary else 'The model continued after the summary.')
        # Emit independently framed SSE chunks to exercise the actual provider adapter.
        async def stream():
            import json
            if is_summary:
                await release_summary.wait()
            for piece in (answer[:20], answer[20:]):
                yield 'data: ' + json.dumps({'choices': [{'delta': {'content': piece}}]}) + '\n\n'
                await asyncio.sleep(0)
            yield 'data: [DONE]\n\n'
        return StreamingResponse(stream(), media_type='text/event-stream')

    model = uvicorn.Server(uvicorn.Config(
        Starlette(routes=[Route('/v1/chat/completions', model_response, methods=['POST'])]),
        host='127.0.0.1', port=model_port, log_level='error', access_log=False))
    web = uvicorn.Server(uvicorn.Config(_with_oauth_routes(Starlette()), host='127.0.0.1',
                                        port=server_port, log_level='error', access_log=False))
    tasks = [asyncio.create_task(model.serve()), asyncio.create_task(web.serve())]
    browser = None
    try:
        for _ in range(200):
            if model.started and web.started:
                break
            await asyncio.sleep(.05)
        assert model.started and web.started
        database = shared_database(get_settings().state_dir.resolve())
        repo = WorkspaceRepository(database)
        repo.save_setting('local', 'endpoints', {'summarization': {'enabled': True}})
        store = GenerationStore(database)
        parent = None
        cid = None
        for index in range(4):
            body = {'text': f'Historical user prompt {index}.', 'endpoint': 'openAI', 'model': 'mock-test-model'}
            if cid is not None:
                body.update({'conversationId': cid, 'parentMessageId': parent})
            job, fresh = store.begin('local', body)
            assert fresh
            assert store.finish('local', job.run_id, status='complete', text=f'Historical answer {index}.')
            cid, parent = job.conversation_id, job.response_message_id
        with database.connect() as connection:
            # Conversation metadata is independent of the compacted transcript.
            connection.execute('UPDATE conversations SET title=? WHERE id=?',
                               ('Summary regression conversation', cid))
            count_before = connection.execute('SELECT count(*) FROM messages WHERE conversation_id=?',
                                              (cid,)).fetchone()[0]
        async with (playwright.async_playwright() as manager,
                    httpx.AsyncClient(base_url=f'http://127.0.0.1:{server_port}') as http):
            try:
                browser = await manager.chromium.launch(headless=True)
            except playwright.Error as exc:
                if "Executable doesn't exist" in str(exc):
                    pytest.skip('Chromium is not installed')
                raise
            page = await browser.new_page(viewport={'width': 1280, 'height': 800})
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            conversation_url = f'http://127.0.0.1:{server_port}/c/{cid}'
            await page.goto(conversation_url, wait_until='domcontentloaded')
            gauge = page.get_by_test_id('token-usage')
            await gauge.press('Enter')
            compact_button = page.get_by_role('button', name='Compact context', exact=True)
            await playwright.expect(compact_button).to_be_enabled(timeout=15000)
            async with page.expect_response(
                lambda response: response.url.endswith('/api/agents/chat/compact')
                and response.request.method == 'POST',
            ) as response_info:
                await compact_button.click()
            response = await response_info.value
            assert response.status == 202, await response.text()
            receipt = await response.json()
            assert receipt['requestId'] == 'manual'
            assert store.latest('local', cid).run_id == receipt['runId']
            await page.goto(f'http://127.0.0.1:{server_port}/c/new', wait_until='domcontentloaded')
            await page.goto(conversation_url, wait_until='domcontentloaded')
            await playwright.expect(page.get_by_test_id('token-usage')).to_have_attribute(
                'aria-busy', 'true', timeout=15000)
            release_summary.set()
            for _ in range(200):
                run = store.latest('local', cid)
                if run and run.status not in {'running', 'requires_action'}:
                    break
                await asyncio.sleep(.05)
            assert run and run.status == ('error' if fail_first else 'complete')
            assert receipt['runId'] == run.run_id
            terminal = (await http.get(f'/api/agents/chat/compact/{run.run_id}/manual')).json()
            assert terminal['status'] == ('failed' if fail_first else 'complete')
            assert terminal['responseMessage']['messageId'] == run.response_message_id
            if fail_first:
                # Error must render and the original composer must become usable
                # without reloading the page or trusting a stale SSE snapshot.
                await page.get_by_text('The model provider request failed (HTTPStatusError).', exact=False).first.wait_for(timeout=15000)
                await playwright.expect(page.get_by_test_id('token-usage')).to_have_attribute(
                    'aria-busy', 'false', timeout=15000)
                await playwright.expect(page.get_by_test_id('text-input')).to_be_editable(timeout=15000)
                await page.get_by_test_id('token-usage').press('Enter')
                retry_button = page.get_by_role('button', name='Compact context', exact=True)
                await playwright.expect(retry_button).to_be_enabled(timeout=15000)
                async with page.expect_response(
                    lambda response: response.url.endswith('/api/agents/chat/compact')
                    and response.request.method == 'POST',
                ) as retry_info:
                    await retry_button.click()
                retry_response = await retry_info.value
                assert retry_response.status == 202, await retry_response.text()
                receipt = await retry_response.json()
                for _ in range(200):
                    run = store.latest('local', cid)
                    if run and run.run_id == receipt['runId'] and run.status not in {'running', 'requires_action'}:
                        break
                    await asyncio.sleep(.05)
                assert run and run.status == 'complete'
            history = store.history('local', cid)
            assert len(history) == 1, history
            assert history[0]['role'] == 'system'
            assert 'Keep context from earlier exchanges' in history[0]['content']
            assert len(received) == (2 if fail_first else 1)
            assert 'Historical user prompt 0.' in str(received[0]['messages'])
            assert 'checkpoint' in received[0]['messages'][-1]['content'].lower()
            with database.connect() as connection:
                count_after = connection.execute('SELECT count(*) FROM messages WHERE conversation_id=?',
                                                 (cid,)).fetchone()[0]
            assert count_after == count_before + (2 if fail_first else 1)
            await playwright.expect(page.get_by_test_id('token-usage')).to_have_attribute(
                'aria-busy', 'false', timeout=15000)
            await page.get_by_test_id('text-input').fill('Please continue now.')
            await page.locator('button[type="submit"]').first.click()
            await page.get_by_text('The model continued after the summary.', exact=True).first.wait_for(timeout=15000)
            assert not errors, errors
            assert len(received) >= 2
            continued = received[-1]['messages']
            assert any('<summary>' in item.get('content', '') for item in continued
                       if isinstance(item.get('content'), str))
            assert not any('Historical user prompt 0.' in str(item) for item in continued)
            await page.reload()
            await page.get_by_text('The model continued after the summary.', exact=True).first.wait_for(timeout=15000)
    finally:
        release_summary.set()
        if browser is not None:
            await browser.close()
        model.should_exit = web.should_exit = True
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=15)
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_scheduled_agents_context_meter_after_compaction(tmp_path, monkeypatch):
    playwright = pytest.importorskip('playwright.async_api')
    port = _port()
    monkeypatch.setenv('LOCAL_SHELL_MCP_WORKSPACE_ROOT', str(tmp_path))
    monkeypatch.setenv('LOCAL_SHELL_MCP_STATE_DIR', str(tmp_path / '.local-shell-mcp'))
    monkeypatch.setenv('LOCAL_SHELL_MCP_AUTH_MODE', 'none')
    monkeypatch.setenv('LOCAL_SHELL_MCP_UI_ENABLED', 'true')
    monkeypatch.setenv('LOCAL_SHELL_MCP_REMOTE_ENABLED', 'false')
    get_settings.cache_clear()
    web = uvicorn.Server(uvicorn.Config(_with_oauth_routes(Starlette()), host='127.0.0.1',
                                        port=port, log_level='error', access_log=False))
    task = asyncio.create_task(web.serve())
    try:
        for _ in range(200):
            if web.started:
                break
            await asyncio.sleep(.05)
        assert web.started
        database = shared_database(get_settings().state_dir.resolve())
        repo = WorkspaceRepository(database)
        store = GenerationStore(database)
        body = {'endpoint': 'agents', 'model': 'scheduled-model'}
        cid = repo.create_conversation('local', body)['conversationId']
        turn, _ = store.begin('local', {**body, 'conversationId': cid, 'text': 'Old turn'})
        store.finish('local', turn.run_id, status='complete', text='Old reply')
        summary, _ = store.begin('local', {**body, 'conversationId': cid,
                                         'parentMessageId': turn.response_message_id, 'text': 'Compact'})
        store.stage_summary('local', summary.run_id, 'Recent context only', 80, manual=True)
        store.record_context_usage('local', summary.run_id, {
            'runId': summary.run_id, 'agentId': 'scheduled-agent', 'channel': 'Router',
            'model': body['model'], 'provider': 'virtual', 'compactionStatus': 'complete',
            'contextBudget': 950000, 'remainingContextTokens': 944478,
            'breakdown': {'maxContextTokens': 1000000, 'instructionTokens': 5442,
                          'summaryTokens': 80, 'messageTokens': 0},
        })
        store.finish('local', summary.run_id, status='complete')

        async with playwright.async_playwright() as manager:
            try:
                browser = await manager.chromium.launch(headless=True)
            except playwright.Error as exc:
                if "Executable doesn't exist" in str(exc):
                    pytest.skip('Chromium is not installed')
                raise
            try:
                page = await browser.new_page()
                await page.goto(f'http://127.0.0.1:{port}/c/{cid}')
                meter = page.get_by_test_id('token-usage').get_by_role('meter')
                for _ in range(2):
                    await playwright.expect(meter).to_have_attribute('aria-valuenow', '5522', timeout=15000)
                    await playwright.expect(meter).to_have_attribute('aria-valuemax', '1000000')
                    await page.reload()
            finally:
                await browser.close()
    finally:
        web.should_exit = True
        await asyncio.wait_for(task, timeout=15)
        get_settings.cache_clear()

"""Fisch Event Hub: single-process, read-only LAN event API and local capture UI."""
from __future__ import annotations
import argparse
import asyncio
from contextlib import asynccontextmanager
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import sys
import threading
import time

from fastapi import FastAPI, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fisch_events import HistoryError
from fisch_service import Config, CaptureService


def resource(name):
    return Path(getattr(sys,'_MEIPASS',Path(__file__).resolve().parent))/name


def sse(event, data, event_id=None):
    prefix = '' if event_id is None else f'id: {event_id}\n'
    return prefix+f'event: {event}\ndata: '+json.dumps(data,ensure_ascii=False,allow_nan=False)+'\n\n'


def create_app(service):
    @asynccontextmanager
    async def lifespan(app):
        yield
        await asyncio.to_thread(service.stop,True)

    app = FastAPI(title='Fisch Event Hub',version='1.0',lifespan=lifespan)
    app.state.service = service
    app.add_middleware(CORSMiddleware,allow_origins=service.config.snapshot()['cors_origins'],
                       allow_methods=['GET'],allow_headers=['Last-Event-ID'],allow_credentials=False)

    @app.exception_handler(HistoryError)
    async def history_error(request, exc):
        return JSONResponse(status_code=409,content={'error':exc.reason,**exc.metadata})

    @app.get('/',include_in_schema=False)
    @app.get('/admin',include_in_schema=False)
    @app.get('/client',include_in_schema=False)
    def client():
        return FileResponse(resource('reference-client.html'),media_type='text/html')

    @app.get('/api/health')
    def health():
        state = service.status()
        return {'ok':state['capture']!='failed','started_at':state['started_at'],**service.hub.metadata()}

    @app.get('/api/status')
    def status():
        return service.status()

    @app.get('/api/catches')
    def catches(after_id: int | None = None, session_id: str | None = None):
        return service.hub.history(after_id,session_id)

    @app.get('/api/catches/latest')
    def latest():
        return service.hub.latest()

    @app.get('/api/debug')
    def debug():
        if not service.config.snapshot()['debug']:
            raise HTTPException(404,'Enable local debug mode to retain OCR output/images')
        with service.lock:
            return {'session_id':service.hub.session_id,'captures':list(service.debug)}

    @app.get('/api/events')
    async def events(request: Request, after_id: int | None = None, session_id: str | None = None):
        cursor = request.headers.get('last-event-id')
        if cursor is not None:
            try:
                after_id = int(cursor)
            except ValueError:
                raise HTTPException(400,'Last-Event-ID must be an integer')
        try:
            subscriber,replay,metadata = service.hub.subscribe(after_id,session_id)
        except HistoryError as exc:
            reset = {'reason':exc.reason,**exc.metadata}
            async def unavailable():
                yield sse('reset',reset)
            return StreamingResponse(unavailable(),media_type='text/event-stream',headers={'Cache-Control':'no-cache, no-transform','X-Accel-Buffering':'no'})

        async def generate():
            try:
                yield 'retry: 2000\n'+sse('session',metadata)
                for event in replay:
                    if subscriber.dropped:
                        yield sse('reset',{'reason':'slow_subscriber',**service.hub.metadata()})
                        return
                    yield sse('fish_caught',event.json(),event.event_id)
                while not await request.is_disconnected():
                    try:
                        event = await asyncio.wait_for(subscriber.queue.get(),timeout=10)
                    except asyncio.TimeoutError:
                        yield ': heartbeat\n\n'
                        continue
                    if event is None:
                        yield sse('reset',{'reason':'slow_subscriber',**service.hub.metadata()})
                        return
                    yield sse('fish_caught',event.json(),event.event_id)
            finally:
                service.hub.unsubscribe(subscriber)
        return StreamingResponse(generate(),media_type='text/event-stream',headers={'Cache-Control':'no-cache, no-transform','X-Accel-Buffering':'no'})

    return app


def data_directory():
    return Path(os.environ.get('LOCALAPPDATA',Path.home()))/'SpaceGoatFisch'


def run_tests(directory, smoke=False):
    import unittest
    import test_fisch_hub
    directory.mkdir(parents=True,exist_ok=True)
    with (directory/'test-results.txt').open('w',encoding='utf-8') as output:
        result = unittest.TextTestRunner(stream=output,verbosity=2).run(unittest.defaultTestLoader.loadTestsFromModule(test_fisch_hub))
    if not result.wasSuccessful():
        print((directory/'test-results.txt').read_text(encoding='utf-8'))
        return 1
    print(f'{result.testsRun} event hub tests passed.')
    if smoke:
        from fisch_desktop import launch_gui
        from fisch_ocr import TesseractEngine, RapidOCREngine
        import cv2
        image = cv2.imread(str(resource('tests/fixtures/fisch-chat.png')))
        if image is None:
            raise RuntimeError('Missing packaged regression image')
        counts = {}
        for name,engine in [('tesseract',TesseractEngine({})),('rapidocr',RapidOCREngine({}))]:
            result = engine.read(image)
            if not result.rows:
                raise RuntimeError(name+' returned no OCR text')
            counts[name] = {'rows':len(result.rows),'latency_ms':result.latency_ms}
        service = CaptureService(Config(directory))
        http,thread = launch_server(service,'127.0.0.1',0)
        try:
            wait_for_server(http,thread)
            # Uvicorn chooses an ephemeral port when port=0.
            port = http.servers[0].sockets[0].getsockname()[1]
            import urllib.request
            with urllib.request.urlopen(f'http://127.0.0.1:{port}/api/health',timeout=5) as response:
                assert json.load(response)['ok']
            launch_gui(service,'127.0.0.1',port,http,smoke=True)
        finally:
            http.should_exit = True
            thread.join(timeout=10)
        (directory/'smoke-results.txt').write_text(json.dumps({'ocr':counts,'http':'passed','desktop':'opened and closed'},indent=2),encoding='utf-8')
    return 0


def launch_server(service,host,port):
    import uvicorn
    server = uvicorn.Server(uvicorn.Config(create_app(service),host=host,port=port,workers=1,
                                           log_config=None,access_log=False,proxy_headers=False,timeout_graceful_shutdown=3))
    thread = threading.Thread(target=server.run,name='http',daemon=True)
    thread.start()
    return server,thread


def wait_for_server(server,thread):
    deadline = time.monotonic()+10
    while not server.started:
        if not thread.is_alive() or time.monotonic()>deadline:
            raise RuntimeError('HTTP server failed to start; check address, port and server.log')
        time.sleep(.05)


def main():
    parser = argparse.ArgumentParser(description='Fisch Event Hub (one process / one worker)')
    parser.add_argument('--data-dir',type=Path,default=data_directory())
    parser.add_argument('--host')
    parser.add_argument('--port',type=int)
    parser.add_argument('--headless',action='store_true')
    parser.add_argument('--start',action='store_true',help='Start capture immediately using saved region')
    parser.add_argument('--region',nargs=4,type=int,metavar=('LEFT','TOP','WIDTH','HEIGHT'))
    parser.add_argument('--self-test',action='store_true')
    parser.add_argument('--smoke-test',action='store_true')
    parser.add_argument('--build',action='store_true')
    args = parser.parse_args()
    if args.self_test or args.smoke_test:
        return run_tests(args.data_dir,args.smoke_test)
    if args.build:
        import PyInstaller.__main__
        PyInstaller.__main__.run([str(resource('SpaceGoatFisch.spec')),'--noconfirm'])
        return 0
    args.data_dir.mkdir(parents=True,exist_ok=True)
    handler = RotatingFileHandler(args.data_dir/'server.log',maxBytes=2000000,backupCount=3,encoding='utf-8')
    logging.basicConfig(handlers=[handler],level=logging.INFO)
    config = Config(args.data_dir)
    changes = {key:value for key,value in {'host':args.host,'port':args.port,'region':args.region}.items() if value is not None}
    if changes:
        config.update(changes)
    settings = config.snapshot()
    service = CaptureService(config)
    server,thread = launch_server(service,settings['host'],settings['port'])
    try:
        wait_for_server(server,thread)
        if args.start:
            service.start()
        if args.headless:
            print(f"Fisch Event Hub listening on {settings['host']}:{settings['port']}",flush=True)
            while thread.is_alive():
                thread.join(timeout=.5)
            return 0
        from fisch_desktop import launch_gui
        return launch_gui(service,settings['host'],settings['port'],server)
    except KeyboardInterrupt:
        return 0
    finally:
        service.stop(True)
        server.should_exit = True
        thread.join(timeout=10)


if __name__ == '__main__':
    try:
        code = main()
    except Exception:
        import traceback
        report = traceback.format_exc()
        directory = data_directory()
        directory.mkdir(parents=True,exist_ok=True)
        (directory/'startup-error.txt').write_text(report,encoding='utf-8')
        if sys.stderr:
            sys.stderr.write(report)
        code = 1
    raise SystemExit(code)

"""Capture/OCR workers and local configuration for the single-process hub."""
from __future__ import annotations
from collections import deque
import base64
import json
import logging
from pathlib import Path
import queue
import threading
import time
import numpy as np
from fisch_catalog import load_catalog
from fisch_events import CatchParser, EventHub, MessageTracker, reconstruct, utc_now
from fisch_ocr import make_engine

DEFAULT_CONFIG = {
    'host':'0.0.0.0', 'port':8765, 'cors_origins':[], 'region':None,
    'capture_interval':2.0, 'change_fraction':.003, 'ocr_retry_seconds':10,
    'ocr_engine':'tesseract', 'hybrid_primary':'tesseract',
    'preprocessing':'Color', 'scale':2, 'psm':6, 'tesseract_path':'',
    'min_confidence':.85, 'max_events':50000, 'subscriber_capacity':256,
    'debug':False, 'debug_history':20, 'diagnostic_history':100,
    'catalog_path':'', 'llm_enabled':False, 'llm_endpoint':'', 'llm_model':'',
    'llm_api_key_env':'FISCH_LLM_API_KEY', 'llm_timeout_seconds':3.0,
}


class Config:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.path = self.directory/'event-hub.json'
        self.lock = threading.RLock()
        values = dict(DEFAULT_CONFIG)
        if self.path.is_file():
            values.update(json.loads(self.path.read_text(encoding='utf-8-sig')))
        elif (self.directory/'config.json').is_file():
            # Migrate capture settings only; old data remains available for the
            # owner to archive. Never load or create a database.
            old = json.loads((self.directory/'config.json').read_text(encoding='utf-8-sig'))
            mapping = {'region':'region','capture_interval':'capture_interval','tesseract_path':'tesseract_path',
                       'tesseract_mode':'preprocessing','tesseract_scale':'scale','tesseract_psm':'psm','ocr_backend':'ocr_engine'}
            for source,target in mapping.items():
                if source in old:
                    values[target] = old[source]
        self.validate(values)
        self.values = values

    @staticmethod
    def validate(v):
        if v['ocr_engine'] not in ('tesseract','rapidocr','hybrid') or v['hybrid_primary'] not in ('tesseract','rapidocr'):
            raise ValueError('Invalid OCR engine')
        if v['preprocessing'] not in ('Color','Contrast','Threshold','Grayscale','Red','Green','Blue'):
            raise ValueError('Invalid preprocessing mode')
        if not .2 <= float(v['capture_interval']) <= 3600:
            raise ValueError('Capture interval must be 0.2-3600 seconds')
        if v['scale'] not in (1,2,3,4) or v['psm'] not in (3,6,11,12):
            raise ValueError('Invalid OCR scale or segmentation mode')
        if not isinstance(v['port'],int) or not 1024 <= v['port'] <= 65535:
            raise ValueError('Port must be 1024-65535')
        for key in ('max_events','subscriber_capacity','debug_history','diagnostic_history'):
            if type(v[key]) is not int or v[key] < 1:
                raise ValueError(key+' must be a positive integer')
        if not 0 <= v['min_confidence'] <= 1 or not 0 <= v['change_fraction'] <= 1 or v['ocr_retry_seconds'] < .2:
            raise ValueError('Invalid confidence, change fraction, or retry interval')
        if not isinstance(v['cors_origins'],list) or not all(isinstance(o,str) for o in v['cors_origins']):
            raise ValueError('cors_origins must be a list of origins')
        if v['region'] is not None and (not isinstance(v['region'],list) or len(v['region'])!=4 or not all(type(x) is int for x in v['region']) or v['region'][2]<30 or v['region'][3]<20):
            raise ValueError('Region must be [left, top, width >= 30, height >= 20] in physical pixels')
        for key in ('catalog_path','llm_endpoint','llm_model','llm_api_key_env'):
            if not isinstance(v[key],str):
                raise ValueError(key+' must be text')
        if type(v['llm_enabled']) is not bool or not .1 <= v['llm_timeout_seconds'] <= 30:
            raise ValueError('Invalid LLM enablement or timeout')
        for key in ('species','rarities','modifiers'):
            if key in v and (not isinstance(v[key],list) or not all(isinstance(x,str) and x.strip() for x in v[key])):
                raise ValueError(key+' must be a list of nonempty strings')
        if 'rarities' in v and not v['rarities']:
            raise ValueError('At least one rarity is required')

    def snapshot(self):
        with self.lock:
            return json.loads(json.dumps(self.values))

    def update(self, changes):
        with self.lock:
            values = self.values | changes
            self.validate(values)
            self.directory.mkdir(parents=True,exist_ok=True)
            temp = self.path.with_suffix('.tmp')
            temp.write_text(json.dumps(values,indent=2),encoding='utf-8')
            temp.replace(self.path)
            self.values = values


class CaptureService:
    def __init__(self, config):
        self.config = config
        settings = config.snapshot()
        self.hub = EventHub(settings['max_events'],settings['subscriber_capacity'])
        self.lock = threading.RLock()
        self.control_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.stop_event.set()
        self.threads = []
        self.frames = queue.Queue(maxsize=1)
        self.started_at = utc_now()
        self.metrics = {'capture':'stopped','ocr':'idle','frames_captured':0,'unchanged_frames_skipped':0,
                        'ocr_executions':0,'ocr_latency_ms':None,'messages_reconstructed':0,
                        'parsed_catches':0,'rejected_messages':0,'ambiguous_messages':0,
                        'duplicate_observations_suppressed':0,'frames_dropped':0,'ocr_failures':0,
                        'last_successful_catch':None,'last_error':None,'tracking':'Awaiting first viewport'}
        self.rejected = deque(maxlen=settings['diagnostic_history'])
        self.debug = deque(maxlen=settings['debug_history'])
        self.preview = ''
        self.tracker = MessageTracker()
        self.parser = self.make_parser(settings)
        from fisch_resolution import CatchResolver, HTTPModel
        self.resolver = CatchResolver(self.parser,HTTPModel(settings) if settings['llm_enabled'] else None)

    @staticmethod
    def make_parser(settings):
        catalog = load_catalog(settings['catalog_path']) if settings.get('catalog_path') else load_catalog()
        return CatchParser(settings.get('species'),settings.get('rarities'),settings.get('modifiers'),catalog)

    def status(self):
        with self.lock:
            return {'started_at':self.started_at,**self.metrics,**self.hub.diagnostics(),
                    'monitoring':not self.stop_event.is_set(), 'region':self.config.snapshot()['region'],
                    'ocr_engine':self.config.snapshot()['ocr_engine'], 'recent_rejections':list(self.rejected),
                    'catalog':self.parser.catalog.summary(), 'resolution':self.resolver.status()}

    def update(self, **changes):
        with self.lock:
            self.metrics.update(changes)

    def start(self):
        with self.control_lock:
            if any(t.is_alive() for t in self.threads):
                raise ValueError('Capture workers are still active; wait for stop to finish')
            settings = self.config.snapshot()
            if settings['region'] is None:
                raise ValueError('Select a chat region first')
            # Catalog and resolver are startup-scoped; restart to change them.
            # Preserve viewport tracking over stop/start to avoid replaying
            # messages still visible. A changed region starts a new baseline.
            if getattr(self,'tracked_region',None) != settings['region']:
                self.tracker = MessageTracker()
            self.tracked_region = settings['region']
            self.frames = queue.Queue(maxsize=1)
            self.stop_event.clear()
            self.update(capture='starting',ocr='loading',last_error=None)
            self.threads = [threading.Thread(target=self.capture_loop,args=(settings,),name='capture',daemon=True),
                            threading.Thread(target=self.ocr_loop,args=(settings,),name='ocr',daemon=True)]
            for thread in self.threads:
                thread.start()

    def stop(self, wait=False):
        self.stop_event.set()
        if wait:
            for thread in self.threads:
                thread.join(timeout=20)
        self.update(capture='stopping' if any(t.is_alive() for t in self.threads) else 'stopped')

    def capture_loop(self, settings):
        import mss
        left,top,width,height = settings['region']
        last, last_ocr = None, 0
        try:
            with mss.mss() as capture:
                self.update(capture='running')
                while not self.stop_event.is_set():
                    began = time.monotonic()
                    try:
                        frame = np.array(capture.grab({'left':left,'top':top,'width':width,'height':height}))[:,:,:3].copy()
                        observed = utc_now()
                        with self.lock:
                            self.metrics['frames_captured'] += 1
                        # RGB difference retains colored and neutral text. Mild
                        # background noise does not trigger a full OCR pass.
                        changed = last is None or np.mean(np.max(np.abs(frame.astype(np.int16)-last.astype(np.int16)),axis=2)>12) >= settings['change_fraction']
                        if changed or began-last_ocr >= settings['ocr_retry_seconds']:
                            try:
                                self.frames.put_nowait((frame,observed))
                            except queue.Full:
                                try:
                                    self.frames.get_nowait()
                                except queue.Empty:
                                    pass
                                self.frames.put_nowait((frame,observed))
                                with self.lock:
                                    self.metrics['frames_dropped'] += 1
                            last,last_ocr = frame,began
                        else:
                            with self.lock:
                                self.metrics['unchanged_frames_skipped'] += 1
                    except Exception as exc:
                        logging.exception('Capture failed; retrying')
                        self.update(last_error=str(exc),capture='retrying')
                    self.stop_event.wait(max(.01,settings['capture_interval']-(time.monotonic()-began)))
        except Exception as exc:
            self.update(last_error=str(exc),capture='failed')
            self.stop_event.set()
        finally:
            if self.metrics['capture'] != 'failed':
                self.update(capture='stopped')

    def process(self, result, observed_at, frame=None):
        settings = self.config.snapshot()
        messages = reconstruct(result.rows)
        before = self.tracker.suppressed
        fresh = self.tracker.update(messages)
        with self.lock:
            self.preview = '\n'.join(row.text for row in result.rows)
            self.metrics['ocr_executions'] += result.executions
            self.metrics['ocr_latency_ms'] = round(result.latency_ms,2)
            self.metrics['messages_reconstructed'] += len(messages)
            self.metrics['duplicate_observations_suppressed'] += self.tracker.suppressed-before
            self.metrics['tracking'] = self.tracker.diagnostic
            self.metrics['ocr'] = 'running'
        accepted = []
        for message in fresh:
            if not re_catch(message.raw_text):
                continue
            try:
                if not message.complete:
                    raise ValueError('Partial/clipped message retained for possible continuation')
                parsed = self.resolver.resolve(message.raw_text)
            except ValueError as exc:
                with self.lock:
                    self.metrics['rejected_messages'] += 1
                    self.rejected.append({'observed_at':observed_at,'raw_text':message.raw_text,'reason':str(exc)})
                continue
            issues = list(result.issues)
            if message.confidence is None or message.confidence < settings['min_confidence']:
                issues.append('Low or unavailable OCR confidence; inspect original text')
            event = self.hub.publish(parsed,message,result.engine,observed_at,issues)
            accepted.append(event)
            with self.lock:
                self.metrics['parsed_catches'] += 1
                self.metrics['ambiguous_messages'] += bool(event.inspection_reasons)
                self.metrics['last_successful_catch'] = event.json()
        if settings['debug']:
            self.record_debug(result,observed_at,frame)
        return accepted

    def record_debug(self, result, observed_at, frame):
        # Explicit opt-in; both count and image dimensions are bounded. JPEG
        # diagnostics are kept only in RAM, never an unbounded evidence folder.
        import cv2
        image = None
        if frame is not None:
            ratio = min(1,1280/frame.shape[1],720/frame.shape[0])
            small = cv2.resize(frame,None,fx=ratio,fy=ratio)
            ok,encoded = cv2.imencode('.jpg',small,[cv2.IMWRITE_JPEG_QUALITY,65])
            if ok:
                image = base64.b64encode(encoded).decode('ascii')
        with self.lock:
            self.debug.append({'observed_at':observed_at,'engine':result.engine,'latency_ms':result.latency_ms,
                               'rows':[{'text':r.text,'box':r.box,'confidence':r.confidence} for r in result.rows],
                               'inspection_reasons':result.issues,'image_jpeg_base64':image})

    def ocr_loop(self, settings):
        engine = None
        try:
            while not self.stop_event.is_set():
                try:
                    frame,observed = self.frames.get(timeout=.25)
                except queue.Empty:
                    continue
                try:
                    if engine is None:
                        engine = make_engine(settings,self.parser)
                    result = engine.read(frame)
                    if not self.stop_event.is_set():
                        self.process(result,observed,frame)
                except Exception as exc:
                    logging.exception('OCR failed; monitoring continues')
                    with self.lock:
                        self.metrics['ocr_failures'] += 1
                        self.metrics['ocr_executions'] += 1
                    self.update(ocr='retrying',last_error=str(exc))
        finally:
            self.update(ocr='stopped')


def re_catch(text):
    # Malformed catch candidates still appear in rejection diagnostics.
    return 'caught' in text.casefold() or ('[system]' in text.casefold() and 'kg' in text.casefold())

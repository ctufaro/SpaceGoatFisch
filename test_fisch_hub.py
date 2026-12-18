"""Deterministic parsing, capture pipeline, concurrency, replay and real HTTP tests."""
import asyncio
from dataclasses import FrozenInstanceError
import http.client
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from fisch_events import CatchParser, OCRRow, Message, MessageTracker, EventHub, HistoryError, reconstruct, utc_now
from fisch_ocr import HybridEngine, OCRResult, parse_tsv, preprocess
from fisch_service import Config, CaptureService
from spacegoat_fisch_server import launch_server, wait_for_server

A = '[System] gambit has perfectly caught a Limited 4.0kg Nuclear Santa Walrus!'
B = '[System] 12345 has caught a Limited 2.2kg Shiny Thankful Cinnamon Cod!'


def message(text=A,y=0):
    return Message(text,(0,y,500,y+20),.97,True)


def rows(*texts):
    return tuple(OCRRow(text,(0,i*22,500,i*22+20),.97) for i,text in enumerate(texts))


def publish(hub,text=A):
    return hub.publish(CatchParser().parse(text),message(text),'test',utc_now())


class ParserTests(unittest.TestCase):
    def test_single_line_perfect(self):
        p = CatchParser().parse(A)
        self.assertEqual((p.username,p.species,p.weight_kg,p.perfect_catch),('gambit','Santa Walrus',4.,True))
        self.assertEqual(p.modifiers,('Nuclear',))

    def test_numeric_username_multiple_modifiers_decimal_nonperfect(self):
        p = CatchParser().parse(B)
        self.assertEqual((p.username,p.weight_kg,p.species,p.perfect_catch),('12345',2.2,'Cinnamon Cod',False))
        self.assertEqual(p.modifiers,('Shiny','Thankful'))

    def test_multiline_three_or_more_rows(self):
        groups = reconstruct(rows('[System] AlanandAedan has perfectly caught a','Limited 2.2kg Shiny','Thankful Cinnamon Cod!'))
        self.assertEqual(len(groups),1)
        self.assertEqual(CatchParser().parse(groups[0].raw_text).species,'Cinnamon Cod')
        self.assertIn('\n',groups[0].raw_text)

    def test_missing_malformed_fields_never_invented(self):
        for text in [A.replace('4.0kg','badkg'),A.replace('gambit',''),A.rstrip('!'),A.replace('4.0kg','-4kg'),A.replace('4.0kg','0kg')]:
            with self.subTest(text=text),self.assertRaises(ValueError):
                CatchParser().parse(text)

    def test_unknown_optional_fields_are_null_and_flagged(self):
        p = CatchParser().parse(A.replace('Nuclear Santa Walrus','Uncatalogued Creature'))
        self.assertIsNone(p.species)
        self.assertEqual(p.modifiers,())
        self.assertTrue(p.issues)

    def test_longest_species_suffix_and_custom_dictionary(self):
        p = CatchParser(species=['Bass','Sea Bass'],modifiers=['Shiny']).parse('[System] Mixed_CASE has caught a Rare 1.25kg Shiny Sea Bass!')
        self.assertEqual(p.species,'Sea Bass')
        self.assertEqual(p.modifiers,('Shiny',))

    def test_partial_top_bottom_and_simultaneous(self):
        groups = reconstruct(rows('4.0kg Nuclear Santa Walrus!',A,B,'[System] other has caught a Limited'))
        self.assertFalse(groups[0].complete)
        self.assertEqual(sum(g.complete for g in groups),2)
        self.assertFalse(groups[-1].complete)

    def test_optional_description_null_and_decimal_comma(self):
        p = CatchParser().parse('[System] 77 has caught an Unusual 4,5kg!')
        self.assertEqual(p.weight_kg,4.5)
        self.assertIsNone(p.species)


class TrackingTests(unittest.TestCase):
    def test_repeated_frames_suppressed(self):
        tracker = MessageTracker()
        self.assertEqual(len(tracker.update([message()])),1)
        for _ in range(3):
            self.assertEqual(tracker.update([message()]),[])
        self.assertEqual(tracker.suppressed,3)
        self.assertIn('identical viewport',tracker.diagnostic)

    def test_legitimate_identical_append_and_scroll(self):
        tracker = MessageTracker()
        tracker.update([message(A,0),message(B,25)])
        fresh = tracker.update([message(B,0),message(B,25)])
        self.assertEqual(len(fresh),1)
        self.assertEqual(fresh[0].raw_text,B)

    def test_multiple_simultaneous_new_announcements(self):
        tracker = MessageTracker()
        tracker.update([message(A)])
        self.assertEqual(len(tracker.update([message(A),message(B,25),message(B,50)])),2)

    def test_fuzzy_observation_not_numeric_catch_identity(self):
        tracker = MessageTracker()
        tracker.update([message(A)])
        self.assertEqual(tracker.update([message(A.replace('perfectly','perfectIy'))]),[])
        self.assertEqual(len(tracker.update([message(A.replace('4.0kg','5.0kg'))])),1)

    def test_empty_read_preserves_anchor_and_redraw_is_suppressed(self):
        tracker = MessageTracker()
        tracker.update([message(A)])
        tracker.update([])
        self.assertEqual(tracker.update([message(A)]),[])
        tracker.update([message(B)])
        self.assertEqual(tracker.update([message(A)]),[])

    def test_fragment_can_complete_across_captures(self):
        tracker = MessageTracker()
        first = reconstruct(rows('[System] gambit has perfectly caught a Limited'))
        self.assertFalse(tracker.update(first)[0].complete)
        next_view = reconstruct(rows('4.0kg Nuclear Santa Walrus!'))
        fresh = tracker.update(next_view)
        self.assertEqual(len(fresh),1)
        self.assertEqual(CatchParser().parse(fresh[0].raw_text).species,'Santa Walrus')


class StoreTests(unittest.TestCase):
    def test_event_contract_immutable_and_session_sequential(self):
        hub = EventHub()
        event = publish(hub)
        data = event.json()
        self.assertEqual((data['schema_version'],data['event_id'],data['event_type']),(1,1,'fish_caught'))
        self.assertEqual(data['modifiers'],['Nuclear'])
        self.assertTrue(data['observed_at'].endswith('Z'))
        self.assertIsInstance(data['weight_kg'],float)
        with self.assertRaises(FrozenInstanceError):
            event.weight_kg = 10
        data['modifiers'].append('bad')
        self.assertEqual(event.modifiers,('Nuclear',))
        self.assertEqual(publish(hub).event_id,2)
        self.assertNotEqual(hub.session_id,EventHub().session_id)

    def test_nullable_confidence_and_species(self):
        hub = EventHub()
        msg = Message(A,(0,0,10,10),None,True)
        data = hub.publish(CatchParser().parse(A),msg,'rapidocr').json()
        self.assertIsNone(data['ocr_confidence'])

    def test_retention_and_session_replay_errors(self):
        hub = EventHub(2)
        for _ in range(3):
            publish(hub)
        self.assertEqual([e['event_id'] for e in hub.history()['events']],[2,3])
        self.assertEqual(len(hub.history(1,hub.session_id)['events']),2)
        for cursor,session,reason in [(0,hub.session_id,'history_unavailable'),(1,'old-session','session_changed'),(1,None,'session_id_required'),(4,hub.session_id,'invalid_cursor')]:
            with self.subTest(reason=reason),self.assertRaises(HistoryError) as caught:
                hub.history(cursor,session)
            self.assertEqual(caught.exception.reason,reason)

    def test_concurrent_producers_are_sequential(self):
        hub = EventHub()
        threads = [threading.Thread(target=lambda:[publish(hub) for _ in range(40)]) for _ in range(4)]
        for t in threads:t.start()
        for t in threads:t.join()
        self.assertEqual([e['event_id'] for e in hub.history()['events']],list(range(1,161)))


class SubscriptionTests(unittest.IsolatedAsyncioTestCase):
    async def test_two_subscribers_each_receive_full_event(self):
        hub = EventHub()
        a,_,_ = hub.subscribe(0,hub.session_id)
        b,_,_ = hub.subscribe(0,hub.session_id)
        await asyncio.to_thread(publish,hub)
        self.assertEqual((await a.queue.get()).event_id,1)
        self.assertEqual((await b.queue.get()).event_id,1)
        hub.unsubscribe(a)
        hub.unsubscribe(b)
        self.assertEqual(hub.diagnostics()['connected_subscribers'],0)

    async def test_atomic_replay_to_live_handoff(self):
        hub = EventHub()
        publish(hub)
        subscriber,replay,_ = hub.subscribe(0,hub.session_id)
        await asyncio.to_thread(publish,hub)
        self.assertEqual([e.event_id for e in replay],[1])
        self.assertEqual((await subscriber.queue.get()).event_id,2)
        hub.unsubscribe(subscriber)
        publish(hub)
        reconnect,replay,_ = hub.subscribe(1,hub.session_id)
        self.assertEqual([e.event_id for e in replay],[2,3])
        hub.unsubscribe(reconnect)

    async def test_slow_subscriber_does_not_block_fast_subscriber(self):
        hub = EventHub(subscriber_capacity=2)
        slow,_,_ = hub.subscribe(0,hub.session_id)
        fast,_,_ = hub.subscribe(0,hub.session_id)
        for expected in range(1,6):
            await asyncio.to_thread(publish,hub)
            self.assertEqual((await fast.queue.get()).event_id,expected)
        self.assertTrue(slow.dropped)
        self.assertIsNone(await slow.queue.get())
        self.assertEqual(hub.diagnostics()['slow_subscribers'],1)
        hub.unsubscribe(fast)

    async def test_thread_bridge_is_bounded_before_loop_can_drain(self):
        hub = EventHub(subscriber_capacity=2)
        sub,_,_ = hub.subscribe(0,hub.session_id)
        # Synchronous publishes deliberately hold this event loop busy.
        for _ in range(100):publish(hub)
        self.assertTrue(sub.dropped)
        self.assertLessEqual(len(sub.pending),2)
        await asyncio.sleep(0)
        self.assertIsNone(await sub.queue.get())


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.service = CaptureService(Config(self.folder.name))

    def tearDown(self):
        self.service.stop(True)
        self.folder.cleanup()

    def test_pipeline_raw_utc_confidence_and_duplicates(self):
        result = OCRResult(rows(A,B),'tesseract',25)
        self.assertEqual(len(self.service.process(result,'2026-12-17T21:00:00Z')),2)
        self.assertEqual(self.service.process(result,utc_now()),[])
        state = self.service.status()
        self.assertEqual(state['parsed_catches'],2)
        self.assertEqual(state['duplicate_observations_suppressed'],2)
        self.assertEqual(self.service.hub.history()['events'][0]['observed_at'],'2026-12-17T21:00:00Z')

    def test_rejection_and_ambiguity_diagnostics(self):
        result = OCRResult(rows(A.replace('4.0kg','badkg'),B.replace('Cinnamon Cod','Uncatalogued Fish')),'rapidocr',20)
        accepted = self.service.process(result,utc_now())
        self.assertEqual(len(accepted),1)
        self.assertEqual(self.service.status()['rejected_messages'],1)
        self.assertEqual(self.service.status()['ambiguous_messages'],1)

    def test_worker_survives_transient_ocr_failure(self):
        class Engine:
            count = 0
            def read(inner,frame):
                inner.count += 1
                if inner.count == 1:raise RuntimeError('expected test failure')
                return OCRResult(rows(A),'test',1)
        engine = Engine()
        self.service.stop_event.clear()
        with patch('fisch_service.make_engine',return_value=engine):
            worker = threading.Thread(target=self.service.ocr_loop,args=(self.service.config.snapshot(),))
            self.service.threads = [worker]
            worker.start()
            self.service.frames.put((None,utc_now()))
            deadline = time.monotonic()+3
            while self.service.status()['ocr_failures']<1 and time.monotonic()<deadline:time.sleep(.01)
            self.service.frames.put((None,utc_now()))
            while self.service.status()['parsed_catches']<1 and time.monotonic()<deadline:time.sleep(.01)
            self.service.stop(True)
        self.assertEqual(engine.count,2)
        self.assertEqual(self.service.status()['parsed_catches'],1)

    def test_debug_bounded_and_settings_migration_no_database(self):
        old = Path(self.folder.name)/'config.json'
        old.write_text(json.dumps({'region':[1,2,300,100],'tesseract_mode':'Color','scoring_mode':'count'}))
        migrated = Config(self.folder.name)
        self.assertEqual(migrated.snapshot()['region'],[1,2,300,100])
        self.assertNotIn('scoring_mode',migrated.snapshot())
        self.service.config.update({'debug':True,'debug_history':2})
        # Capacity is configured at service construction.
        bounded = CaptureService(self.service.config)
        for _ in range(4):bounded.process(OCRResult(rows(A),'test',1),utc_now())
        self.assertEqual(len(bounded.debug),2)
        self.assertEqual(list(Path(self.folder.name).glob('*.sqlite3')),[])

    def test_tsv_boxes_and_real_confidence(self):
        tsv='level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n5\t1\t1\t1\t1\t1\t16\t20\t10\t8\t92\tHello\n'
        read=parse_tsv(tsv)
        self.assertEqual(read.boxes,((16,20,26,28),))
        self.assertEqual(read.line_confidences,(92.,))

    def test_preprocessing_keeps_color_and_supports_channel_modes(self):
        import numpy as np
        image=np.zeros((30,100,3),dtype=np.uint8)
        image[5:20,10:60]=[180,40,220]
        for mode in ['Color','Contrast','Grayscale','Threshold','Red','Green','Blue']:
            self.assertEqual(preprocess(image,mode,2).shape[:2],(92,232))

    def test_hybrid_skips_secondary_for_strong_known_message(self):
        engine = HybridEngine({'ocr_engine':'hybrid'},CatchParser())
        class Primary:
            name='tesseract'
            def read(self,image):return OCRResult(rows(A),'tesseract',1)
        engine.primary=Primary()
        self.assertEqual(engine.read(None).executions,1)
        self.assertIsNone(engine.secondary)

    def test_hybrid_recovers_failure_and_flags_disagreement(self):
        engine = HybridEngine({'ocr_engine':'hybrid'},CatchParser())
        class Primary:
            name='tesseract'
            def read(self,image):raise RuntimeError('offline')
        class Secondary:
            def read(self,image):return OCRResult(rows(B),'rapidocr',1)
        engine.primary,engine.secondary=Primary(),Secondary()
        result=engine.read(None)
        self.assertEqual(result.engine,'rapidocr')
        self.assertTrue(result.issues)
        class Weak:
            name='tesseract'
            def read(self,image):return OCRResult((OCRRow(A,(0,0,500,20),.5),),'tesseract',1)
        engine.primary=Weak()
        self.assertIn('disagree',engine.read(None).issues[0])


class HTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder=tempfile.TemporaryDirectory()
        cls.config=Config(cls.folder.name)
        cls.config.update({'cors_origins':['http://client.local']})
        cls.service=CaptureService(cls.config)
        cls.server,cls.thread=launch_server(cls.service,'127.0.0.1',0)
        wait_for_server(cls.server,cls.thread)
        cls.port=cls.server.servers[0].sockets[0].getsockname()[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.should_exit=True
        cls.thread.join(timeout=10)
        cls.service.stop(True)
        cls.folder.cleanup()

    def request(self,path,method='GET',headers=None):
        conn=http.client.HTTPConnection('127.0.0.1',self.port,timeout=4)
        conn.request(method,path,headers=headers or {})
        response=conn.getresponse()
        data=response.read()
        result=(response.status,dict(response.getheaders()),data)
        conn.close()
        return result

    def stream(self,path,headers=None):
        conn=http.client.HTTPConnection('127.0.0.1',self.port,timeout=4)
        conn.request('GET',path,headers=headers or {})
        response=conn.getresponse()
        self.assertEqual(response.status,200)
        return conn,response

    def next_event(self,response):
        lines=[]
        while True:
            line=response.readline().decode().strip()
            if not line and lines:return '\n'.join(lines)
            if line:lines.append(line)
            elif response.isclosed():raise AssertionError('Stream closed')

    def test_health_status_history_latest_and_readonly(self):
        for path in ['/api/health','/api/status','/api/catches','/api/catches/latest']:
            status,_,body=self.request(path)
            self.assertEqual(status,200)
            self.assertIn('session_id',json.loads(body))
        self.assertEqual(self.request('/api/catches','POST')[0],405)
        self.assertEqual(self.request('/api/tournament','POST')[0],404)
        self.assertEqual(self.request('/client')[0],200)
        self.assertEqual(self.request('/api/debug')[0],404)

    def test_http_cursor_errors_and_cors(self):
        publish(self.service.hub)
        status,_,body=self.request('/api/catches?after_id=0&session_id=old')
        self.assertEqual(status,409)
        self.assertEqual(json.loads(body)['error'],'session_changed')
        status,headers,_=self.request('/api/status',headers={'Origin':'http://client.local'})
        self.assertEqual(headers.get('access-control-allow-origin'),'http://client.local')
        self.assertEqual(self.request('/api/status','OPTIONS',{'Origin':'http://client.local','Access-Control-Request-Method':'GET'})[0],200)

    def test_sse_full_payload_two_clients_disconnect_reconnect_and_session_reset(self):
        hub=self.service.hub
        initial=hub.metadata()['latest_event_id'] or 0
        path=f'/api/events?after_id={initial}&session_id={hub.session_id}'
        a,ra=self.stream(path)
        b,rb=self.stream(path)
        try:
            self.assertIn('event: session',self.next_event(ra))
            self.assertIn('event: session',self.next_event(rb))
            event=publish(hub)
            self.assertIn('id: '+str(event.event_id),self.next_event(ra))
            payload=self.next_event(rb)
            data=json.loads(payload.split('data: ',1)[1])
            self.assertEqual(data,event.json())
        finally:
            ra.close();a.close();rb.close();b.close()
        publish(hub)
        c,rc=self.stream(path,{'Last-Event-ID':str(event.event_id)})
        try:
            self.next_event(rc)
            self.assertIn('id: '+str(event.event_id+1),self.next_event(rc))
        finally:rc.close();c.close()
        d,rd=self.stream('/api/events?after_id=1&session_id=old-session')
        try:self.assertIn('session_changed',self.next_event(rd))
        finally:rd.close();d.close()
        deadline=time.monotonic()+3
        while hub.diagnostics()['connected_subscribers'] and time.monotonic()<deadline:time.sleep(.02)
        self.assertEqual(hub.diagnostics()['connected_subscribers'],0)


class ScreenshotRegressionTests(unittest.TestCase):
    def test_real_chat_image_both_engines(self):
        import cv2
        from dataclasses import asdict
        from fisch_ocr import TesseractEngine, RapidOCREngine
        from spacegoat_fisch_server import resource
        image = cv2.imread(str(resource('tests/fixtures/fisch-chat.png')))
        self.assertIsNotNone(image)
        expected = json.loads(resource('tests/fixtures/fisch-chat.expected.json').read_text())
        counts = {}
        for name,engine in [('tesseract',TesseractEngine({'preprocessing':'Color'})),('rapidocr',RapidOCREngine({'preprocessing':'Color'}))]:
            result = engine.read(image)
            self.assertTrue(result.rows)
            self.assertTrue(all(len(row.box)==4 for row in result.rows))
            candidates = []
            for msg in reconstruct(result.rows):
                try:
                    parsed = asdict(CatchParser().parse(msg.raw_text))
                    parsed['modifiers'] = list(parsed['modifiers'])
                    parsed = {key:parsed[key] for key in ('username','species','rarity','weight_kg','modifiers','perfect_catch')}
                    candidates.append(parsed)
                except ValueError:
                    pass
            counts[name] = sum(candidate in expected for candidate in candidates)
        self.assertEqual(counts['tesseract'],5,counts)  # Void Wood is not in the supplied catalog.
        self.assertGreaterEqual(counts['rapidocr'],2,counts)


class CatalogResolutionTests(unittest.TestCase):
    def test_catalog_counts_and_startup_cache(self):
        from fisch_catalog import load_catalog
        a,b = load_catalog(),load_catalog()
        self.assertIs(a,b)
        self.assertEqual(a.summary()['species'],1651)
        self.assertEqual((len(a.mutations),len(a.attributes),len(a.rarities)),(404,7,18))

    def test_reported_cookie_ginger_snapper_regression(self):
        parsed=CatchParser().parse('[System] FifthSparkGMZ has perfectly caught a Limited 2.0kg Cookie Ginger Snapper!')
        self.assertEqual(parsed.species,'Ginger Snapper')
        self.assertEqual(parsed.mutations,('Cookie',))
        self.assertEqual(parsed.attributes,())
        self.assertFalse(parsed.issues)

    def test_longest_species_suffix_before_modifier_classification(self):
        from dataclasses import replace
        from fisch_catalog import load_catalog
        catalog=replace(load_catalog(),species=('Snapper','Ginger Snapper','Cookie Ginger Snapper'))
        parsed=CatchParser(catalog=catalog).parse('[System] 12345 has caught a Limited 2kg Cookie Ginger Snapper!')
        self.assertEqual(parsed.species,'Cookie Ginger Snapper')
        self.assertEqual(parsed.modifiers,())

    def test_attributes_mutations_and_multiword_names(self):
        parsed=CatchParser().parse('[System] PlayerA has caught a Limited 2kg Shiny Giant Nuclear Santa Walrus!')
        self.assertEqual(parsed.modifiers,('Shiny','Giant','Nuclear'))
        self.assertEqual(parsed.mutations,('Nuclear',))
        self.assertEqual(parsed.attributes,('Shiny','Giant'))

    def test_known_modifiers_after_unknown_text_are_not_lost(self):
        parsed=CatchParser().parse('[System] PlayerA has caught a Limited 2kg Shiny Mystery Nuclear Strange Giant Santa Walrus!')
        self.assertEqual(parsed.modifiers,('Shiny','Nuclear','Giant'))
        self.assertEqual(parsed.unrecognized_text,('Mystery','Strange'))
        self.assertTrue(parsed.issues)

    def test_unknown_species_and_rarity_are_retained(self):
        parsed=CatchParser().parse('[System] PlayerA has caught a FutureRarity 2kg Shiny Undocumented Creature!')
        self.assertIsNone(parsed.rarity)
        self.assertIsNone(parsed.species)
        self.assertEqual(parsed.attributes,('Shiny',))
        self.assertIn('Undocumented Creature',parsed.unrecognized_text)
        self.assertIn('rarity: FutureRarity',parsed.unrecognized_text)

    def test_multiword_and_plus_rarities(self):
        for rarity in ('Limited+','Divine Secret'):
            parsed=CatchParser().parse('[System] PlayerA has caught a '+rarity+' 2kg Cookie Ginger Snapper!')
            self.assertEqual(parsed.rarity,rarity)

    def test_no_hard_rarity_rejection_from_species_metadata(self):
        parsed=CatchParser().parse('[System] PlayerA has caught a Rare 2kg Cookie Ginger Snapper!')
        self.assertEqual(parsed.rarity,'Rare')
        self.assertEqual(parsed.species,'Ginger Snapper')

    def test_ambiguous_modifier_segmentation_is_flagged(self):
        from dataclasses import replace
        from fisch_catalog import load_catalog
        catalog=replace(load_catalog(),mutations=('A B','A','B'))
        parsed=CatchParser(catalog=catalog).parse('[System] PlayerA has caught a Limited 2kg A B Santa Walrus!')
        self.assertEqual(parsed.modifiers,())
        self.assertEqual(parsed.unrecognized_text,('A B',))
        self.assertTrue(any('Ambiguous' in reason for reason in parsed.issues))

    def test_fully_deterministic_catch_never_calls_model(self):
        from fisch_resolution import CatchResolver
        model=unittest.mock.Mock(side_effect=AssertionError('Should not call LLM'))
        resolver=CatchResolver(CatchParser(),model)
        self.assertEqual(resolver.resolve(A).resolution_method,'deterministic')
        model.assert_not_called()
        self.assertEqual(resolver.status()['llm_calls'],0)

    def test_disabled_model_preserves_unknown_text(self):
        from fisch_resolution import CatchResolver
        resolver=CatchResolver(CatchParser())
        parsed=resolver.resolve(A.replace('Nuclear','Mystery'))
        self.assertEqual(parsed.unrecognized_text,('Mystery',))
        self.assertEqual(resolver.status()['llm_calls'],0)

    def test_model_resolves_typo_with_original_evidence(self):
        from fisch_resolution import CatchResolver
        model=unittest.mock.Mock(return_value={'species':'Ginger Snapper','modifiers':['Cookie'],'rarity':'Limited'})
        resolver=CatchResolver(CatchParser(),model)
        parsed=resolver.resolve('[System] PlayerA has caught a Limited 2kg Cokie Ginger Snapper!')
        self.assertEqual(parsed.mutations,('Cookie',))
        self.assertEqual(parsed.resolution_method,'llm_assisted')
        self.assertTrue(parsed.issues)
        self.assertEqual(resolver.status()['llm_calls'],1)

    def test_model_can_disambiguate_valid_modifier_segmentation(self):
        from dataclasses import replace
        from fisch_catalog import load_catalog
        from fisch_resolution import CatchResolver
        parser=CatchParser(catalog=replace(load_catalog(),mutations=('A B','A','B')))
        model=lambda *_:{'species':'Santa Walrus','modifiers':['A','B'],'rarity':'Limited'}
        parsed=CatchResolver(parser,model).resolve('[System] PlayerA has caught a Limited 2kg A B Santa Walrus!')
        self.assertEqual(parsed.modifiers,('A','B'))
        self.assertEqual(parsed.resolution_method,'llm_assisted')

    def test_model_failure_hallucination_and_word_deletion_preserve_catch(self):
        from fisch_resolution import CatchResolver
        raw='[System] PlayerA has caught a Limited 2kg Mystery Nuclear Santa Walrus!'
        for model in [unittest.mock.Mock(side_effect=TimeoutError()),
                      lambda *_:{'species':'Invented Species','modifiers':[],'rarity':'Limited'},
                      lambda *_:{'species':'Santa Walrus','modifiers':['Nuclear'],'rarity':'Limited'}]:
            parsed=CatchResolver(CatchParser(),model).resolve(raw)
            self.assertEqual(parsed.species,'Santa Walrus')
            self.assertIn('Mystery',parsed.unrecognized_text)
            self.assertEqual(parsed.resolution_method,'deterministic')

    def test_service_exposes_classification_and_never_discards_unrecognized_catch(self):
        with tempfile.TemporaryDirectory() as folder:
            service=CaptureService(Config(folder))
            raw='[System] PlayerA has caught a UnknownRarity 2kg Giant Void Wood!'
            events=service.process(OCRResult(rows(raw),'test',1),utc_now())
            self.assertEqual(len(events),1)
            data=events[0].json()
            self.assertEqual(data['raw_text'],raw)
            self.assertIsNone(data['rarity'])
            self.assertEqual(data['attributes'],['Giant'])
            self.assertIn('Void Wood',data['unrecognized_text'])
            self.assertEqual(service.status()['catalog']['species'],1651)
            self.assertFalse(service.status()['resolution']['llm_enabled'])

    def test_http_model_uses_configured_endpoint_without_real_network(self):
        from fisch_resolution import HTTPModel
        import os
        from fisch_service import DEFAULT_CONFIG
        settings=dict(DEFAULT_CONFIG)
        settings.update(llm_endpoint='http://127.0.0.1:9999/v1/chat/completions',llm_model='configured-model')
        result={'species':'Ginger Snapper','modifiers':['Cookie'],'rarity':'Limited'}
        response=unittest.mock.MagicMock()
        response.__enter__.return_value.read.return_value=json.dumps({'choices':[{'message':{'content':json.dumps(result)}}]}).encode()
        opener=unittest.mock.Mock()
        opener.open.return_value=response
        with patch.dict(os.environ,{'FISCH_LLM_API_KEY':'fake-test-key'}),patch('fisch_resolution.build_opener',return_value=opener):
            actual=HTTPModel(settings)(CatchParser().parse('[System] PlayerA has caught a Limited 2kg Cokie Ginger Snapper!'),CatchParser())
        self.assertEqual(actual,result)
        request=opener.open.call_args.args[0]
        self.assertEqual(json.loads(request.data)['model'],'configured-model')
        self.assertEqual(opener.open.call_args.kwargs['timeout'],3.)

    def test_unknown_rarity_model_correction_does_not_change_catch_identity(self):
        from fisch_resolution import CatchResolver
        model=lambda *_:{'species':'Ginger Snapper','modifiers':['Cookie'],'rarity':'Limited'}
        result=CatchResolver(CatchParser(),model).resolve('[System] PlayerA has caught a Limlted 2kg Cookie Ginger Snapper!')
        self.assertEqual(result.rarity,'Limited')
        self.assertEqual((result.username,result.weight_kg),('PlayerA',2.))
        self.assertEqual(result.resolution_method,'llm_assisted')

    def test_source_catalog_is_bundled_and_is_not_reopened_per_parse(self):
        from fisch_catalog import load_catalog
        catalog=load_catalog()
        parser=CatchParser(catalog=catalog)
        with patch('pathlib.Path.open',side_effect=AssertionError('Unexpected catalog read')):
            parser.parse(A)
            parser.parse(B)


    def test_invalid_catalog_fails_clearly(self):
        from fisch_catalog import load_catalog
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'bad.json'
            path.write_text('{"schema_version":2}')
            with self.assertRaisesRegex(ValueError,'schema'):
                load_catalog(str(path))


if __name__=='__main__':
    unittest.main()

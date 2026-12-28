"""Confirmed alerts and ordinary motion remain separate even before Coral backfill."""
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'deploy/pi4/app'))
import person_alerts as tags
import library_query


class PersonLinks(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.ns=dict(CFG=dict(central=True),indexed_path=lambda row,root:root/row['path'])
        self.db=sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.row_factory=sqlite3.Row
        self.db.execute('CREATE TABLE files(camera,id,name,kind,bytes,mtime,epoch,path,sha,PRIMARY KEY(camera,id))')
        self.db.execute('CREATE TABLE media_analysis(camera,id,source_sha,source_mtime,source_bytes,payload)')
        tags.prepare(self.db)
        self.event=dict(camera='cm5',epoch=100.,kind='person',id='a'*24,zoneName='Gate',confirmedEpochs=[99.5,100.])
        tags.store(self.db,self.event)
        self.db.commit()

    def upload(self,stem,end,metadata_first):
        meta=json.dumps(dict(cameraId='cm5',recording=dict(captureStartedEpoch=end-15,captureEndedEpoch=end))).encode()
        files=[(stem+'.json',meta),(stem+'.mkv',b'video')]
        for name,body in files if metadata_first else reversed(files):
            sha=hashlib.sha256(body).hexdigest()
            (self.root/name).write_bytes(body)
            self.db.execute('INSERT INTO files VALUES(?,?,?,?,?,?,?,?,?)',('cm5',name,name,'videos',len(body),0,end,name,sha))
            self.db.commit()
            tags.on_import(self.db,self.ns,self.root,'cm5',name,'videos',end,name,sha)

    def results(self,**kwargs):
        query={k:[v]for k,v in kwargs.items()}
        items,result=library_query.search(self.db,query)
        tags.decorate(self.db,items,result,query)
        return items

    def test_delayed_arrival_and_both_import_orders(self):
        self.upload('motion-before',99.4,False)
        self.assertEqual(self.results(alert=self.event['id']),[])
        self.upload('motion-first',99.7,True)
        self.upload('motion-last',114.8,False)
        hits=self.results(alert=self.event['id'])
        self.assertEqual([r['name'] for r in hits],['motion-last.mkv','motion-first.mkv'])
        self.assertEqual(hits[0]['personAlerts'][0]['seconds'],.2)
        self.assertEqual(len(self.results(q='person alert')),2)
        self.assertEqual(len(self.results(alert='ordinary')),1)
        self.db.execute("UPDATE files SET sha='replaced' WHERE name='motion-last.mkv'")
        self.assertEqual(len(self.results(alert='all')),1)

    def test_zone_without_person_is_separate(self):
        tags.store(self.db,dict(self.event,id='b'*24,kind='zone',epoch=200.,confirmedEpochs=[200.],duration=15))
        self.upload('motion-zone',210.,False)
        self.assertEqual(self.results(alert='all'),[])
        self.assertEqual(self.results(alert='zones')[0]['motionZones'],['Gate'])
        self.assertEqual(self.results(alert='ordinary'),[])
        with self.assertRaises(ValueError):
            self.results(alert='cm5')

import json,tempfile,unittest
from pathlib import Path
from PIL import Image
from hud_dataset_validator import audit

class DatasetTests(unittest.TestCase):
    def setUp(self):self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.rows=[]
    def tearDown(self):self.tmp.cleanup()
    def sample(self,id,model='compass',split='train',session='capture01',labels='0 .5 .5 .6 .6\n1 .75 .5 .06 .06\n',conditions=None,color=1):
        img=Path(model)/'images'/split/(id+'.png');lab=Path(model)/'labels'/split/(id+'.txt')
        for p in (img,lab):(self.root/p).parent.mkdir(parents=True,exist_ok=True)
        Image.new('RGB',(100,80),(color,0,0)).save(self.root/img);(self.root/lab).write_text(labels)
        self.rows.append({'schema_version':1,'id':id,'model':model,'split':split,'session':session,'source_frame':id,'label_status':'reviewed','conditions':conditions or ['edge','front'],'image':str(img),'label':str(lab),'crop_size':[100,80]})
    def result(self):
        (self.root/'manifest.jsonl').write_text('\n'.join(json.dumps(r) for r in self.rows));return audit(self.root)
    def test_valid_edge(self):
        self.sample('one');r=self.result();self.assertFalse(r['errors']);self.assertEqual(r['coverage']['compass/train/edge_geometry'],1)
    def test_split_session_leak(self):
        self.sample('one');self.sample('two',split='val',color=2);self.assertTrue(any('session leaks' in x for x in self.result()['errors']))
    def test_exact_duplicate_cross_split(self):
        self.sample('one');self.sample('two',split='val',session='capture02');self.assertTrue(any('duplicate leaks' in x for x in self.result()['errors']))
    def test_unreviewed_labels(self):
        self.sample('one');self.rows[0]['label_status']='prediction';self.assertTrue(self.result()['errors'])
    def test_edge_mislabel(self):
        self.sample('one',labels='0 .5 .5 .6 .6\n1 .5 .5 .06 .06\n');self.assertTrue(any('edge tag' in x for x in self.result()['errors']))
    def test_unknown_class(self):
        self.sample('one',labels='0 .5 .5 .6 .6\n3 .75 .5 .06 .06\n');self.assertTrue(self.result()['errors'])
    def test_compass_negative(self):
        self.sample('one',labels='0 .5 .5 .6 .6\n',conditions=['negative']);self.assertFalse(self.result()['errors'])
    def test_target_occlusion(self):
        self.sample('one',model='target',labels='1 .5 .5 .3 .3\n',conditions=['occluded']);self.assertFalse(self.result()['errors'])
    def test_bad_geometry(self):
        self.sample('one',labels='0 .5 .5 .3 .3\n1 .85 .5 .04 .04\n');self.assertTrue(any('outside ring' in x for x in self.result()['errors']))
    def test_path_escape(self):
        self.sample('one');self.rows[0]['image']='../outside.png';self.assertTrue(self.result()['errors'])
    def test_both_marker_types_rejected(self):
        self.sample('one',labels='0 .5 .5 .6 .6\n1 .75 .5 .06 .06\n2 .25 .5 .06 .06\n');self.assertTrue(self.result()['errors'])

if __name__=='__main__':unittest.main()

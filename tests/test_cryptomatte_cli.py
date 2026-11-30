"""Public Cryptomatte contract; independent PNG decoding and pinned display pixels."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
import zlib
from jsonschema import Draft202012Validator

parser=argparse.ArgumentParser()
for name in ('exe','fixture-exe','runtime-dir','schema-dir'):parser.add_argument('--'+name,type=Path,required=True)
parser.add_argument('--stress',action='store_true',help='run the opt-in isolated 12K/16K comparison')
parser.add_argument('--reference-exe',type=Path,help='released ThumbGen 0.1.6 executable for --stress')
parser.add_argument('--task-timeout-seconds',type=int,default=300,help='per-job timeout for --stress')
args,remaining=parser.parse_known_args()
env=dict(os.environ,OCIO='deliberately-invalid-parent.ocio')
key='PATH' if os.name=='nt' else 'LD_LIBRARY_PATH';env[key]=str(args.runtime_dir.resolve())+os.pathsep+env.get(key,'')
validator=Draft202012Validator(json.loads((args.schema_dir/'protocol-v1.schema.json').read_text(encoding='utf-8')))
jobs_validator=Draft202012Validator(json.loads((args.schema_dir/'jobs-v1.schema.json').read_text(encoding='utf-8')))

def png(path,with_density=False):
    data=Path(path).read_bytes();assert data[:8]==b'\x89PNG\r\n\x1a\n';position=8
    compressed=bytearray();header=density=None
    while position+12<=len(data):
        count=struct.unpack_from('>I',data,position)[0];tag=data[position+4:position+8];payload=data[position+8:position+8+count]
        assert len(payload)==count and zlib.crc32(tag+payload)==struct.unpack_from('>I',data,position+8+count)[0]
        if tag==b'IHDR':header=struct.unpack('>IIBBBBB',payload)
        if tag==b'IDAT':compressed.extend(payload)
        if tag==b'pHYs':density=struct.unpack('>IIB',payload)
        position+=count+12
        if tag==b'IEND':break
    width,height,depth,kind,compression,filtering,interlace=header
    assert depth==8 and kind in (2,6) and (compression,filtering,interlace)==(0,0,0)
    channels=3 if kind==2 else 4;stride=width*channels;raw=zlib.decompress(compressed);assert len(raw)==height*(stride+1)
    previous=bytearray(stride);pixels=[]
    for y in range(height):
        start=y*(stride+1);mode=raw[start];row=bytearray(raw[start+1:start+1+stride]);assert mode in range(5)
        for x in range(stride):
            a=row[x-channels] if x>=channels else 0;b=previous[x];c=previous[x-channels] if x>=channels else 0
            if mode==1:prediction=a
            elif mode==2:prediction=b
            elif mode==3:prediction=(a+b)//2
            elif mode==4:
                p=a+b-c;distance=(abs(p-a),abs(p-b),abs(p-c));prediction=(a,b,c)[distance.index(min(distance))]
            else:prediction=0
            row[x]=(row[x]+prediction)&255
        pixels.extend(tuple(row[x:x+channels]) for x in range(0,stride,channels));previous=row
    return (width,height,pixels,density) if with_density else (width,height,pixels)

def jpeg_geometry_and_density(data):
    assert data[:2]==b'\xff\xd8'
    position=2;size=density=None
    while position+4<=len(data):
        assert data[position]==0xff
        marker=data[position+1]
        if marker==0xda:break
        length=struct.unpack_from('>H',data,position+2)[0]
        payload=data[position+4:position+2+length]
        assert length>=2 and len(payload)==length-2
        if marker==0xe0 and payload.startswith(b'JFIF\0'):
            density=struct.unpack_from('>BHH',payload,7)
        if marker in (0xc0,0xc1,0xc2):
            height,width=struct.unpack_from('>HH',payload,1)
            size=(width,height)
        position+=2+length
    return size,density

EXPECTED=[(194,72,209),(178,148,123),(194,72,209),(0,0,0),(47,107,44),(83,163,162),(200,47,238),(172,173,94)]
MATRIX_WIDTH,MATRIX_HEIGHT=137,513
MATRIX_LAYERS=[f'Object{layer:02d}' for layer in range(6)]
MATRIX_RGBA=[(*EXPECTED[0],191),(*EXPECTED[7],128),(0,0,0,0),(*EXPECTED[0],32)]

class Cryptomatte(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp=tempfile.TemporaryDirectory(prefix='thumbgen-crypto-cli-');cls.root=Path(cls.temp.name)
        process=subprocess.run([str(args.fixture_exe),'--fixtures',str(cls.root/'资料 with spaces')],env=env,capture_output=True,text=True,encoding='utf-8',timeout=60)
        assert process.returncode==0,process.stderr
        cls.inputs=json.loads(process.stdout);cls.original={name:hashlib.sha256(Path(path).read_bytes()).hexdigest() for name,path in cls.inputs.items()}
    @classmethod
    def tearDownClass(cls):
        assert cls.original=={name:hashlib.sha256(Path(path).read_bytes()).hexdigest() for name,path in cls.inputs.items()},'source bytes changed'
        cls.temp.cleanup()
    def setUp(self):
        self.directory=Path(tempfile.mkdtemp(dir=self.root));self.output=self.directory/'preview.png'
    def invoke(self,*command,exit=0):
        process=subprocess.run([str(args.exe),*map(str,command),'--json'],env=env,capture_output=True,text=True,encoding='utf-8',timeout=60)
        self.assertEqual(process.returncode,exit,process.stdout+process.stderr)
        rows=[json.loads(line) for line in process.stdout.splitlines() if line.strip()];self.assertTrue(rows)
        for row in rows:validator.validate(row)
        return rows
    def convert(self,source='valid',*options,exit=0):
        return self.invoke('convert',self.inputs[source],'--visualize','cryptomatte','--channels','Object','--output',self.output,*options,exit=exit)[0]
    def batch(self,jobs,exit=3,defaults=None):
        request={'schema_version':1,'execution':{'workers':2,'thread_budget':4,'memory_budget_mib':1024},'jobs':jobs}
        if defaults is not None:request['defaults']=defaults
        jobs_validator.validate(request);path=self.directory/'jobs.json';path.write_text(json.dumps(request),encoding='utf-8')
        rows=self.invoke('batch','--manifest',path,exit=exit);results={row['id']:row for row in rows if row['type']=='result'}
        self.assertEqual(set(results),{job['id'] for job in jobs});self.assertEqual(len(rows),len(jobs)+1)
        return [results[job['id']] for job in jobs]+[rows[-1]]
    def job(self,name,source,**options):
        return {'id':name,'input':self.inputs[source],'sequence_id':'fixed','options':{'visualization':'cryptomatte','channels':'Object','invalid_values':'error','threads':2,**options},'outputs':[{'path':str(self.directory/(name+'.png'))}]}
    def test_capabilities_inspect_and_default_classification(self):
        self.assertIn('cryptomatte',self.invoke('capabilities')[0]['visualization_modes'])
        self.assertIn('auto',self.invoke('capabilities')[0]['visualization_modes'])
        part=self.invoke('inspect',self.inputs['valid'])[0]['parts'][0]
        self.assertEqual(part['cryptomatte_families'],['Object']);self.assertTrue(all(c['kind']=='data' for c in part['candidates']))
        result=self.invoke('convert',self.inputs['valid'],'--output',self.output,exit=4)[0]
        self.assertEqual(result['error']['code'],'visualization_required');self.assertFalse(self.output.exists())
    def test_all_ranks_opaque_ids_signed_weights_and_padding(self):
        result=self.convert();self.assertEqual(png(self.output),(8,1,EXPECTED))
        self.assertEqual(result['cryptomatte']['ranks'],6);self.assertEqual(result['filter'],'triangle')
        self.assertEqual(result['visualization']['range'],[]);self.assertEqual(result['visualization']['invalid_pixels'],0)
        self.assertEqual(result['colour']['config_basis'],'none')
    def test_identity_size_does_not_interpolate_mapped_ids(self):
        self.convert('identity','--size','32768x32768');self.assertEqual(png(self.output),(1280,3,EXPECTED*480))
    def test_half_coverage(self):
        self.convert('half_coverage');self.assertEqual(png(self.output)[2],EXPECTED)
    def test_unused_broken_embedded_manifest(self):
        result=self.convert();self.assertEqual(result['cryptomatte']['manifest'],{'embedded_attribute':True,'sidecar_attribute':False,'used':False})
    def test_sidecar_not_required_or_opened(self):
        result=self.convert('sidecar');self.assertEqual(png(self.output)[2],EXPECTED)
        self.assertEqual(result['cryptomatte']['manifest'],{'embedded_attribute':False,'sidecar_attribute':True,'used':False})
    def test_legacy_metadata_prefix(self):
        result=self.convert('legacy');self.assertEqual(result['cryptomatte']['metadata_key'],'exr/cryptomatte/test123');self.assertEqual(png(self.output)[2],EXPECTED)
    def test_bad_pixels_magenta(self):
        result=self.convert('bad');expected=list(EXPECTED);expected[1]=expected[2]=(255,0,255)
        self.assertEqual(png(self.output)[2],expected);self.assertEqual(result['visualization']['invalid_pixels'],2)
    def test_bad_pixels_black(self):
        result=self.convert('bad','--invalid-values','black');expected=list(EXPECTED);expected[1]=expected[2]=(0,0,0)
        self.assertEqual(png(self.output)[2],expected);self.assertEqual(result['visualization']['invalid_pixels'],2)
    def test_bad_pixels_error_has_no_output(self):
        result=self.convert('bad','--invalid-values','error',exit=4)
        self.assertEqual(result['error']['code'],'data_invalid_value');self.assertEqual(result['visualization']['invalid_pixels'],2);self.assertFalse(self.output.exists())
    def test_existing_skip_and_failed_replace_preserve_output(self):
        self.convert();before=hashlib.sha256(self.output.read_bytes()).hexdigest()
        result=self.convert('bad','--invalid-values','error','--existing','skip')
        self.assertEqual(result['status'],'skipped');self.assertNotIn('visualization',result)
        result=self.convert('bad','--invalid-values','error','--existing','replace',exit=4)
        self.assertEqual(result['error']['code'],'data_invalid_value');self.assertEqual(hashlib.sha256(self.output.read_bytes()).hexdigest(),before)
    def test_invalid_metadata_layout_or_id_precision(self):
        for source,code in [('no_metadata','cryptomatte_metadata_invalid'),('bad_hash','cryptomatte_metadata_invalid'),('gap','cryptomatte_layout_unsupported'),('missing_last','cryptomatte_layout_unsupported'),('half_id','data_type_unsupported')]:
            with self.subTest(source=source):
                result=self.convert(source,exit=4);self.assertEqual(result['error']['code'],code);self.assertFalse(self.output.exists())
    def test_odd_final_pair(self):
        result=self.convert('odd');self.assertEqual(result['cryptomatte']['ranks'],5);self.assertEqual(png(self.output)[2],EXPECTED)
    def test_streamed_layer_decode_limit(self):
        result=self.convert('many','--max-decode-mib','1');self.assertEqual(result['cryptomatte']['ranks'],20)
        self.assertEqual(result['decoded_mib'],0.25);self.assertEqual(set(png(self.output)[2]),{EXPECTED[0]})
    def test_scanline_matrix_geometry_and_all_ranks(self):
        for source,padded in [('matrix_zip_full',False),('matrix_zips_shifted',False),('matrix_zip_padded',True)]:
            with self.subTest(source=source):
                self.output=self.directory/f'{source}.png'
                result=self.convert(source,'--size','1024','--threads','1','--background','transparent')
                self.assertEqual(result['cryptomatte']['layers'],MATRIX_LAYERS)
                self.assertEqual(result['cryptomatte']['ranks'],12)
                self.assertEqual(result['visualization']['invalid_pixels'],0)
                width,height=MATRIX_WIDTH+(9 if padded else 0),MATRIX_HEIGHT+(6 if padded else 0)
                left,top=(3,2) if padded else (0,0)
                expected=[MATRIX_RGBA[(x-left+y-top)%4] if left<=x<left+MATRIX_WIDTH and top<=y<top+MATRIX_HEIGHT
                          else (0,0,0,0) for y in range(height) for x in range(width)]
                self.assertEqual(png(self.output),(width,height,expected))
    def test_scanline_matrix_invalid_late_ranks(self):
        result=self.convert('matrix_zips_invalid','--threads','1','--invalid-values','error',exit=4)
        self.assertEqual(result['error']['code'],'data_invalid_value')
        self.assertEqual(result['error']['stage'],'visualization')
        self.assertEqual(result['visualization']['invalid_pixels'],2)
        self.assertFalse(self.output.exists())
        result=self.convert('matrix_zips_invalid','--size','1024','--threads','1','--background','transparent')
        self.assertEqual(result['visualization']['invalid_pixels'],2)
        width,height,pixels=png(self.output)
        self.assertEqual((width,height),(MATRIX_WIDTH+9,MATRIX_HEIGHT+6))
        bad=[(i%width,i//width) for i,pixel in enumerate(pixels) if pixel==(255,0,255,255)]
        self.assertEqual(bad,[(3+3,64+2),(3+MATRIX_WIDTH-1,2+MATRIX_HEIGHT-1)])
    def test_scanline_matrix_auto_jpeg_matches_fallback(self):
        options=('--size','121x137','--threads','1','--preset','quality','--max-decode-mib','8','--background','white')
        self.output=self.directory/'auto.jpg'
        result=self.invoke('convert',self.inputs['matrix_zip_full'],'--visualize','auto','--output',self.output,*options)[0]
        self.assertEqual(result['selection']['basis'],'automatic')
        self.assertEqual(result['selection']['chosen']['group'],'Object')
        self.assertEqual(result['cryptomatte']['layers'],MATRIX_LAYERS)
        encoded=self.output.read_bytes()
        self.assertTrue(encoded.startswith(b'\xff\xd8') and encoded.endswith(b'\xff\xd9'))
        self.output=self.directory/'fallback.jpg'
        fallback=self.convert('matrix_fallback_rle',*options)
        self.assertEqual(fallback['cryptomatte']['ranks'],12)
        self.assertEqual((fallback['outputs'][0]['width'],fallback['outputs'][0]['height']),(37,137))
        self.assertEqual(self.output.read_bytes(),encoded)
    def test_scanline_matrix_bounded_decode_budget(self):
        options=('--size','79x193','--threads','1','--background','transparent')
        # 20 MiB covers the bounded codec, strip, and preview reservations.
        # The 769 x 1025 buffered accumulator alone uses over 24 MiB.
        budget=('--max-decode-mib','20')
        result=self.convert('budget_rle',*options,*budget,exit=4)
        self.assertEqual(result['error']['code'],'canvas_limit_exceeded')
        self.assertFalse(self.output.exists())
        self.output=self.directory/'reference.png'
        self.convert('budget_rle',*options,'--max-decode-mib','32')
        expected=png(self.output)
        self.output=self.directory/'bounded.png'
        result=self.convert('budget_zip',*options,*budget)
        self.assertEqual(result['cryptomatte']['ranks'],12)
        self.assertEqual(png(self.output),expected)
    def test_white_and_transparent_background(self):
        self.convert('valid','--background','white');pixels=png(self.output)[2];self.assertEqual(pixels[3],(255,255,255));self.assertEqual(pixels[4],(175,235,171))
        self.output=self.directory/'transparent.png';self.convert('valid','--background','transparent');pixels=png(self.output)[2]
        self.assertEqual(pixels[3],(0,0,0,0));self.assertEqual(pixels[4],(94,214,87,128))
    def test_pixel_aspect_and_density_match_buffered_preview(self):
        for source,png_density,jpeg_density in (
            ('aspect',(100,200,0),(0,72,36)),
            ('aspect_density',(2834,5669,1),(1,72,36)),
        ):
            for fmt,background in (('png',''),('png','transparent'),('jpg',''),('jpg','white')):
                for budget in (64,8):
                    with self.subTest(source=source,format=fmt,background=background,budget=budget):
                        self.output=self.directory/f'{source}-{budget}-{background}.{fmt}'
                        options=('--background',background) if background else ()
                        result=self.convert(source,'--size','4x4','--max-decode-mib',str(budget),*options)
                        output=result['outputs'][0]
                        self.assertEqual((output['width'],output['height']),(4,2))
                        self.assertEqual(result['execution']['admission_mib']>8,budget==64)
                        self.assertTrue(result['cryptomatte']['manifest']['embedded_attribute'])
                        data=self.output.read_bytes()
                        if fmt=='png':
                            width,height,_,density=png(self.output,with_density=True)
                            self.assertEqual((width,height),(4,2))
                            self.assertEqual(density,png_density)
                        else:
                            self.assertEqual(jpeg_geometry_and_density(data),((4,2),jpeg_density))
                        if budget==64:
                            self.assertNotIn(b'cryptomatte/test123/manifest',data)
                            self.assertNotIn(b'synthetic unrelated attribute',data)
                        else:
                            self.assertIn(b'synthetic unrelated attribute',data)
    def test_negative_window_and_orientation(self):
        self.convert('window');width,height,pixels=png(self.output);self.assertEqual((width,height),(6,4))
        self.assertEqual(pixels,[EXPECTED[0] if x in (2,3) and y in (1,2) else (0,0,0) for y in range(4) for x in range(6)])
        self.output=self.directory/'oriented.png';self.convert('oriented');self.assertEqual(png(self.output),(3,2,[EXPECTED[0]]*3+[EXPECTED[7]]*3))
    def test_split_parts_combine_ranks(self):
        result=self.convert('split')
        self.assertEqual(result['cryptomatte']['layers'],['Object00','Object01'])
        self.assertEqual(result['cryptomatte']['ranks'],4)
        self.assertEqual(png(self.output),(2,2,[EXPECTED[1],EXPECTED[3],EXPECTED[3],EXPECTED[3]]))
    def test_explicit_part_must_contain_complete_family(self):
        result=self.convert('split','--part-name','left',exit=4);self.assertEqual(result['error']['code'],'cryptomatte_layout_unsupported');self.assertFalse(self.output.exists())
    def test_auto_batch_matches_colour_and_explicit_cryptomatte(self):
        self.invoke('convert',self.inputs['with_beauty'],'--output',self.output,'--ocio-config','ocio://default')
        colour=self.output.read_bytes()
        self.output=self.directory/'explicit.png'
        self.convert('split')
        crypto=self.output.read_bytes()
        jobs=[]
        for name,source in [('colour','with_beauty'),('auto','split'),('override','split')]:
            job=self.job(name,source)
            del job['sequence_id']
            if name=='colour':job['options']={'ocio_config':'ocio://default'}
            if name=='auto':del job['options']
            jobs.append(job)
        rows=self.batch(jobs,exit=0,defaults={'visualization':'auto'})
        self.assertNotIn('visualization',rows[0])
        self.assertEqual(rows[1]['selection']['basis'],'automatic')
        self.assertEqual(rows[1]['visualization']['mode'],'cryptomatte')
        self.assertEqual(rows[1]['cryptomatte'],rows[2]['cryptomatte'])
        self.assertEqual((self.directory/'colour.png').read_bytes(),colour)
        self.assertEqual((self.directory/'auto.png').read_bytes(),crypto)
        self.assertEqual((self.directory/'override.png').read_bytes(),crypto)
    def test_auto_reports_ambiguity_and_invalid_layout(self):
        for source,code in [('multiple_families','ambiguous_channels'),('gap','cryptomatte_layout_unsupported'),('bad_hash','cryptomatte_metadata_invalid')]:
            with self.subTest(source=source):
                result=self.invoke('convert',self.inputs[source],'--visualize','auto','--output',self.output,exit=4)[0]
                self.assertEqual(result['error']['code'],code)
                self.assertEqual(result['warnings'],[f'TG_EXR_AUTO_SELECTION_UNRESOLVED error_code={code}'])
                self.assertFalse(self.output.exists())
    def test_auto_prefers_semantic_object_family_and_combines_parts(self):
        for source,family in [('object_underscore','CRYPTO_OBJECT'),('object_camel','CryptoObject')]:
            with self.subTest(source=source):
                self.output=self.directory/(source+'.png')
                result=self.invoke('convert',self.inputs[source],'--visualize','auto','--output',self.output)[0]
                self.assertEqual(result['cryptomatte']['layers'],[family+'00',family+'01'])
                chosen=result['selection']['chosen']
                self.assertEqual(chosen['group'],family)
                self.assertIn('object family',chosen['reason'])
                self.assertEqual(result['warnings'],[])
                self.assertEqual(png(self.output),(2,2,[EXPECTED[0]]*4))
    def test_auto_rejects_ambiguous_or_malformed_object_families(self):
        cases=[('mislabeled_object','ambiguous_channels'),('two_objects','ambiguous_channels'),
               ('object_bad_metadata','cryptomatte_metadata_invalid'),('object_bad_layout','cryptomatte_layout_unsupported')]
        for source,code in cases:
            with self.subTest(source=source):
                result=self.invoke('convert',self.inputs[source],'--visualize','auto','--output',self.output,exit=4)[0]
                self.assertEqual(result['error']['code'],code)
                self.assertFalse(self.output.exists())
    def test_explicit_material_overrides_preferred_or_malformed_object(self):
        for source in ['object_camel','object_bad_metadata','object_bad_layout']:
            with self.subTest(source=source):
                self.output=self.directory/(source+'.png')
                result=self.invoke('convert',self.inputs[source],'--visualize','cryptomatte','--channels','CryptoMaterial',
                                   '--output',self.output)[0]
                self.assertEqual(result['selection']['chosen']['group'],'CryptoMaterial')
                self.assertEqual(result['cryptomatte']['layers'],['CryptoMaterial00'])
                self.assertEqual(png(self.output),(2,2,[EXPECTED[7]]*4))
    def test_auto_keeps_colour_over_semantic_object_family(self):
        result=self.invoke('convert',self.inputs['beauty_and_families'],'--visualize','auto','--ocio-config','ocio://default',
                           '--output',self.output)[0]
        self.assertEqual(result['selection']['chosen']['group'],'RGB')
        self.assertNotIn('cryptomatte',result)
    def test_root_rgb_policy_keeps_multiple_families_ambiguous(self):
        result=self.invoke('convert',self.inputs['object_camel'],'--visualize','auto','--selection-policy','root_rgb',
                           '--output',self.output,exit=4)[0]
        self.assertEqual(result['error']['code'],'ambiguous_channels')
        self.assertFalse(self.output.exists())
    def test_auto_sequence_preserves_first_preview_kind(self):
        jobs=[self.job(name,source,visualization='auto',channels='') for name,source in
              [('first','split'),('changed','with_beauty'),('recovered','split')]]
        rows=self.batch(jobs)
        self.assertEqual([row['status'] for row in rows[:-1]],['success','failed','success'])
        self.assertEqual(rows[1]['error']['code'],'sequence_selection_changed')
        self.assertEqual(rows[2]['selection']['lock_status'],'reused')
    def test_pool_sequence_error_restore_and_rank_change(self):
        rows=self.batch([self.job('bad','bad'),self.job('good','valid'),self.job('changed','odd'),self.job('recovered','valid')]);results=rows[:-1]
        self.assertEqual([r.get('error',{}).get('code') for r in results],['data_invalid_value',None,'sequence_selection_changed',None])
        self.assertEqual([r['selection']['lock_status'] for r in (results[1],results[3])],['reused','reused'])
        self.assertEqual(png(self.directory/'good.png')[2],EXPECTED);self.assertEqual(png(self.directory/'recovered.png')[2],EXPECTED)
    def test_sequence_settings_are_fixed(self):
        rows=self.batch([self.job('first','valid'),self.job('changed','valid',invalid_values='black'),self.job('last','valid')])
        self.assertEqual(rows[1]['error']['code'],'sequence_selection_conflict');self.assertEqual(rows[2]['status'],'success')
    def test_data_options_and_family_are_explicit(self):
        for options in [('--data-range','0,1'),('--input-space','linear'),('--ocio-config','missing.ocio')]:
            with self.subTest(options=options):self.convert('valid',*options,exit=2)
        result=self.invoke('convert',self.inputs['valid'],'--visualize','cryptomatte','--output',self.output,exit=2)[0];self.assertEqual(result['error']['code'],'invalid_request')
        result=self.invoke('convert',self.inputs['valid'],'--visualize','cryptomatte','--channels','Object00','--output',self.output,exit=4)[0];self.assertEqual(result['error']['code'],'cryptomatte_metadata_invalid')

def stress_process(command,timeout):
    process=subprocess.run(list(map(str,command)),env=env,capture_output=True,text=True,encoding='utf-8',timeout=timeout)
    if process.returncode:
        raise AssertionError(f'{command[0]} exited {process.returncode}\n{process.stdout}{process.stderr}')
    return process.stdout


def stress_batch(exe,root,inputs,label,memory_mib,decode_mib):
    sizes=[((960,960),(960,480)),((426,260),(426,213))]
    jobs=[dict(id=name,input=path,outputs=[
        dict(path=str(root/f'{label}-{name}-{size[0]}.jpg'),size=list(size),format='jpeg')
        for size,_ in sizes]) for name,path in inputs.items()]
    request=dict(schema_version=1,execution=dict(workers=1,thread_budget=1,memory_budget_mib=memory_mib,
                 task_timeout_ms=args.task_timeout_seconds*1000),defaults=dict(threads=1,max_decode_mib=decode_mib,
                 background='black',invalid_values='error',visualization='cryptomatte',channels='Object'),jobs=jobs)
    jobs_validator.validate(request)
    manifest=root/f'{label}.json'
    manifest.write_text(json.dumps(request),encoding='utf-8')
    stdout=stress_process([exe,'batch','--manifest',manifest,'--json'],len(jobs)*args.task_timeout_seconds+60)
    rows=[json.loads(line) for line in stdout.splitlines() if line]
    for row in rows:validator.validate(row)
    assert len(rows)==len(jobs)+1 and rows[-1]['type']=='summary',rows
    previews={}
    for job,row in zip(jobs,rows):
        assert (row['type'],row['id'],row['status'])==('result',job['id'],'success'),row
        assert row['cryptomatte']['ranks']==12 and row['cryptomatte']['layers']==MATRIX_LAYERS,row
        assert row['visualization']['invalid_pixels']==row['visualization']['clipped_components']==0,row
        execution=row['execution']
        assert execution['worker_id'] and execution['memory_budget_mib']==memory_mib,execution
        assert 0<execution['admission_mib']<=memory_mib-execution['fixed_reserve_mib'],execution
        assert len(row['outputs'])==len(sizes),row
        for requested,output,(_,expected_size) in zip(job['outputs'],row['outputs'],sizes):
            assert (output['path'],output['status'])==(requested['path'],'success'),output
            assert (output['width'],output['height'])==expected_size,output
            image=Path(output['path']).read_bytes()
            assert image.startswith(b'\xff\xd8') and image.endswith(b'\xff\xd9'),output
            previews[job['id'],expected_size]=Path(output['path'])
        print(json.dumps(dict(run=label,id=job['id'],max_decode_mib=decode_mib,memory_budget_mib=memory_mib,
                              admission_mib=execution['admission_mib'],wall_ms=execution['wall_ms'])),flush=True)
    return previews


def compare_stress_previews(reference,bounded):
    from PIL import Image, ImageChops

    assert reference.keys()==bounded.keys(),(reference.keys(),bounded.keys())
    for (name,size),path in reference.items():
        candidate=bounded[name,size]
        with Image.open(path) as expected, Image.open(candidate) as actual:
            assert expected.mode==actual.mode=='RGB' and expected.size==actual.size==size,(path,candidate)
            counts=ImageChops.difference(expected,actual).histogram()
        maximum=max(index%256 for index,count in enumerate(counts) if count)
        mean=sum((index%256)*count for index,count in enumerate(counts))/sum(counts)
        print(json.dumps(dict(id=name,size=size,max_abs_delta=maximum,mean_abs_delta=mean,
                              byte_identical=path.read_bytes()==candidate.read_bytes())),flush=True)
        # A triangle-filter rounding difference can propagate through JPEG encoding.
        assert maximum<=16 and mean<=0.5,(name,size,maximum,mean)


def run_stress():
    reference=json.loads(stress_process([args.reference_exe,'--version','--json'],60))
    assert reference['version']=='0.1.6',reference
    with tempfile.TemporaryDirectory(prefix='thumbgen-crypto-stress-') as temp:
        root=Path(temp)
        inputs=json.loads(stress_process([args.fixture_exe,'--stress-fixtures',root/'fixtures'],
                                         2*args.task_timeout_seconds))
        assert set(inputs)=={'12000-zip','16000-zips'},inputs
        expected=stress_batch(args.reference_exe,root,inputs,'reference',16384,16384)
        bounded=stress_batch(args.exe,root,inputs,'bounded',2048,512)
        compare_stress_previews(expected,bounded)
        print(f'Compared {len(expected)} decoded JPEGs with ThumbGen 0.1.6',flush=True)


if __name__=='__main__':
    if args.stress:
        if args.reference_exe is None:parser.error('--stress requires --reference-exe')
        if not 1<=args.task_timeout_seconds<=86400:parser.error('--task-timeout-seconds must be in 1..86400')
        run_stress()
    else:
        unittest.main(argv=[__file__,*remaining])

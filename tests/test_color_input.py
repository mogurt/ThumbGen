"""ICC/CMYK policy and fixed SDK probes, with independently authored containers.

No product/OIIO writer, colour processor or generated product pixels are used
as the oracle. PNG/TIFF/JPEG fixtures below follow the respective file layouts.
"""
import argparse
import faulthandler
import hashlib
import itertools
import json
import math
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import zlib
from jsonschema import Draft202012Validator

parser=argparse.ArgumentParser()
for name in ('exe','probe-exe','runtime-dir','schema-dir'):
    parser.add_argument('--'+name,type=Path,required=True)
args,remaining=parser.parse_known_args()
env=dict(os.environ)
for variable in ('OCIO','OCIO_ACTIVE_DISPLAYS','OCIO_ACTIVE_VIEWS'):
    env.pop(variable,None)
key='PATH' if os.name=='nt' else 'LD_LIBRARY_PATH'
env[key]=str(args.runtime_dir.resolve())+os.pathsep+env.get(key,'')
validator=Draft202012Validator(json.loads((args.schema_dir/'protocol-v1.schema.json').read_text(encoding='utf-8')))

def read_png(path):
    # Standard-library decoder, following test_cryptomatte_cli's independent I/O.
    data=path.read_bytes();assert data[:8]==b'\x89PNG\r\n\x1a\n'
    position=8;compressed=b''
    while position+12<=len(data):
        count=struct.unpack_from('>I',data,position)[0]
        tag=data[position+4:position+8];payload=data[position+8:position+8+count]
        assert len(payload)==count and zlib.crc32(tag+payload)==struct.unpack_from('>I',data,position+8+count)[0]
        if tag==b'IHDR':width,height,depth,kind,compression,filtering,interlace=struct.unpack('>IIBBBBB',payload)
        if tag==b'IDAT':compressed+=payload
        position+=count+12
        if tag==b'IEND':break
    assert depth==8 and kind in (2,6) and (compression,filtering,interlace)==(0,0,0)
    bands=3 if kind==2 else 4;stride=width*bands;raw=zlib.decompress(compressed)
    assert len(raw)==height*(stride+1)
    previous=bytearray(stride);pixels=[]
    for y in range(height):
        start=y*(stride+1);mode=raw[start];row=bytearray(raw[start+1:start+1+stride]);assert mode in range(5)
        for x in range(stride):
            a=row[x-bands] if x>=bands else 0;b=previous[x];c=previous[x-bands] if x>=bands else 0
            p=a+b-c;distances=(abs(p-a),abs(p-b),abs(p-c))
            prediction=(0,a,b,(a+b)//2,(a,b,c)[distances.index(min(distances))])[mode]
            row[x]=(row[x]+prediction)&255
        pixels.extend(tuple(row[x:x+bands]) for x in range(0,stride,bands));previous=row
    return width,height,pixels

def chunk(tag,data):
    return struct.pack('>I',len(data))+tag+data+struct.pack('>I',zlib.crc32(tag+data)&0xffffffff)

def png_chunk_types(path):
    data=path.read_bytes()
    position=8
    while position<len(data):
        size,kind=struct.unpack_from('>I4s',data,position)
        yield kind
        position+=size+12

def profile(grey=False,gamma=1):
    """Small ICC v2 RGB monitor matrix profile: D50 PCS, unit TRCs.

    These colourants are the D50-adapted Rec.709 matrix, encoded s15Fixed16.
    This is a calibration fixture, not a production profile/ICC oracle.
    """
    def xyz(values):
        return b'XYZ '+b'\0'*4+b''.join(struct.pack('>i',round(x*65536)) for x in values)
    tags=[(b'desc',b'desc'+b'\0'*4+struct.pack('>I',12)+b'Calibration\0'+b'\0'*78),
          (b'cprt',b'text'+b'\0'*4+b'ThumbGen synthetic calibration\0'),
          (b'wtpt',xyz((0.9642,1,0.8249))),
          (b'rXYZ',xyz((0.4360747,0.2225045,0.0139322))),
          (b'gXYZ',xyz((0.3850649,0.7168786,0.0971045))),
          (b'bXYZ',xyz((0.1430804,0.0606169,0.7141733)))]
    if grey:tags=[tag for tag in tags if tag[0] not in (b'rXYZ',b'gXYZ',b'bXYZ')]
    tags += [(name,b'curv'+b'\0'*4+struct.pack('>IH',1,round(gamma*256))) for name in ((b'kTRC',) if grey else (b'rTRC',b'gTRC',b'bTRC'))]
    offset=132+12*len(tags);table=struct.pack('>I',len(tags));body=b''
    for name,data in tags:
        table+=name+struct.pack('>II',offset,len(data))
        padded=data+b'\0'*((-len(data))%4);body+=padded;offset+=len(padded)
    header=bytearray(128)
    struct.pack_into('>I',header,0,offset);header[8:12]=bytes((2,0x10,0,0))
    header[12:24]=b'mntrGRAYXYZ ' if grey else b'mntrRGB XYZ '
    struct.pack_into('>6H',header,24,2026,1,1,0,0,0)
    header[36:40]=b'acsp';header[40:44]=b'MSFT'
    header[68:80]=xyz((0.9642,1,0.8249))[8:]
    return bytes(header)+table+body

def png(icc=None,grey=False,alpha=False):
    data=b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',8,8,8,(4 if grey else 6) if alpha else (0 if grey else 2),0,0,0))
    if icc is not None:data+=chunk(b'iCCP',b'Calibration\0\0'+zlib.compress(icc))
    row=b''.join(bytes(((128,) if grey else (64,128,192))+((a,) if alpha else ())) for a in ((0,64,128,255)*2))
    return data+chunk(b'IDAT',zlib.compress((b'\0'+row)*8))+chunk(b'IEND',b'')

def cmyk_profile():
    # Independently authored calibration LUT, not a printing characterization:
    # neutral XYZ = D50 * (1 - (C+M+Y+K)/4). Affine interpolation is exact.
    white=(.9642,1,.8249)
    lut=b'mft2'+b'\0'*4+bytes((4,3,2,0))+struct.pack('>9i',65536,0,0,0,65536,0,0,0,65536)+struct.pack('>HH',2,2)
    lut+=struct.pack('>8H',*([0,65535]*4))
    for ink in itertools.product((0,1),repeat=4):
        lut+=struct.pack('>3H',*(round(w*(1-sum(ink)/4)*32768) for w in white))
    lut+=struct.pack('>6H',*([0,65535]*3))
    wtpt=b'XYZ '+b'\0'*4+struct.pack('>3i',*(round(w*65536) for w in white))
    tags=[(b'wtpt',wtpt),(b'A2B0',lut)];offset=132+12*len(tags);table=struct.pack('>I',len(tags));body=b''
    for name,data in tags:
        table+=name+struct.pack('>II',offset,len(data));padded=data+b'\0'*((-len(data))%4);body+=padded;offset+=len(padded)
    header=bytearray(profile()[:128]);header[12:24]=b'prtrCMYKXYZ ';struct.pack_into('>I',header,0,offset)
    return bytes(header)+table+body

def jpeg(cmyk=False,icc=None,samples=None):
    """8x8 constant component samples, unit quantizer, DC-only blocks.

    Four-bit DC Huffman codes select categories 0..11 and a one-bit AC code
    supplies EOB. APP14 transform=0 marks inverted Adobe CMYK.
    """
    def segment(marker,data):return bytes((255,marker))+struct.pack('>H',len(data)+2)+data
    n=4 if cmyk else 3
    data=b'\xff\xd8'
    if cmyk:data+=segment(0xee,b'Adobe'+struct.pack('>HHHB',100,0,0,0))
    if icc is not None:data+=segment(0xe2,b'ICC_PROFILE\0'+bytes((1,1))+icc)
    data+=segment(0xdb,b'\0'+b'\1'*64)
    data+=segment(0xc0,struct.pack('>BHHB',8,8,8,n)+b''.join(bytes((i+1,0x11,0)) for i in range(n)))
    dc_counts=bytes((0,0,0,12))+b'\0'*12
    data+=segment(0xc4,b'\0'+dc_counts+bytes(range(12))+b'\x10'+b'\1'+b'\0'*15+b'\0')
    data+=segment(0xda,bytes((n,))+b''.join(bytes((i+1,0)) for i in range(n))+bytes((0,63,0)))
    bits=''
    for sample in ((128,)*n if samples is None else samples):
        difference=8*(sample-128);category=abs(difference).bit_length()
        bits+=format(category,'04b')
        if category:bits+=format(difference if difference>=0 else (1<<category)-1+difference,f'0{category}b')
        bits+='0' # AC EOB.
    bits+='1'*((-len(bits))%8)
    entropy=int(bits,2).to_bytes(len(bits)//8,'big').replace(b'\xff',b'\xff\0')
    return data+entropy+b'\xff\xd9'

def tiff(cmyk=False,icc=None,inkset=1,endian='<',big=False,associated=False,orientation=1,sample_pixels=None):
    n=4 if cmyk or associated else 3
    tags=[(256,4,1,8),(257,4,1,8),(258,3,n,None),(259,3,1,1),
          (262,3,1,5 if cmyk else 2),(273,4,1,None),(277,3,1,n),
          (278,4,1,8),(279,4,1,64*n),(284,3,1,1)]
    if cmyk:tags.append((332,3,1,inkset))
    if associated:tags.append((338,3,1,1))
    if orientation!=1:tags.append((274,3,1,orientation))
    if icc is not None:tags.append((34675,7,len(icc),None))
    tags.sort();offset=(16+8+20*len(tags)+8) if big else (8+2+12*len(tags)+4)
    # BigTIFF can keep BitsPerSample inline (at most 8 bytes).
    body=b'' if big else struct.pack(endian+'H'*n,*([8]*n))
    bits_offset=offset;offset+=len(body)
    icc_offset=offset
    if icc is not None:body+=icc;offset+=len(icc)
    order=b'II' if endian=='<' else b'MM'
    result=order+(struct.pack(endian+'HHHQQ',43,8,0,16,len(tags)) if big else struct.pack(endian+'HIH',42,8,len(tags)))
    for tag,kind,count,value in tags:
        if tag==258:value=bits_offset
        if tag==273:value=offset
        if tag==34675:value=icc_offset
        result+=struct.pack(endian+('HHQ' if big else 'HHI'),tag,kind,count)
        width=8 if big else 4
        if tag==34675 and count<=width:result+=icc.ljust(width,b'\0')
        elif tag==258 and big:result+=struct.pack(endian+'H'*n,*([8]*n)).ljust(width,b'\0')
        else:result+=struct.pack(endian+('H' if kind==3 and count==1 else 'I'),value).ljust(width,b'\0')
    samples=bytes((0,64,128,32)) if cmyk else bytes((32,64,96,128)) if associated else bytes((64,128,192))
    return result+b'\0'*(8 if big else 4)+body+(samples*64 if sample_pixels is None else sample_pixels)

def psd(mode=4):
    # Flat, uncompressed, 8-bit 4-channel PSD composite. PSD stores inverted inks.
    return b'8BPS'+struct.pack('>H6sHIIHH',1,b'\0'*6,4,8,8,8,mode)+b'\0'*12+b'\0\0'+bytes((128,))*256

class ColourInput(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='thumbgen-colour-')
        self.root=Path(self.temp.name);self.target=self.root/'output.png'
    def tearDown(self):self.temp.cleanup()
    def fixture(self,name,data):
        path=self.root/name;path.write_bytes(data);return path
    def run_json(self,exe,command,exit=0,*,ocio=None):
        command=[str(exe),*map(str,command)]
        child_env=env if ocio is None else dict(env,OCIO=str(ocio))
        started=time.monotonic()
        print(f'child start: {command!r}',file=sys.stderr,flush=True)
        try:
            run=subprocess.run(command,env=child_env,capture_output=True,text=True,encoding='utf-8',timeout=45)
        except BaseException as error:
            print(f'child exception: {error!r}',file=sys.stderr,flush=True)
            raise
        finally:
            print(f'child end: elapsed={time.monotonic()-started:.3f}s command={command!r}',file=sys.stderr,flush=True)
        diagnostic=f'command={command!r}\nreturncode={run.returncode}\nstdout={run.stdout!r}\nstderr={run.stderr!r}'
        self.assertEqual(run.returncode,exit,diagnostic)
        try:rows=[json.loads(line) for line in run.stdout.splitlines() if line.strip()]
        except json.JSONDecodeError as error:self.fail(f'invalid JSON: {error}\n{diagnostic}')
        self.assertTrue(rows,f'no JSON records\n{diagnostic}')
        return rows
    def project_config(self):
        return self.fixture('project.ocio',b"""ocio_profile_version: 2
roles:
  scene_linear: working
file_rules:
  - !<Rule> {name: Default, colorspace: working}
displays:
  Preview:
    - !<View> {name: Standard, colorspace: Project Output}
    - !<View> {name: Linear Preview, colorspace: working}
colorspaces:
  - !<ColorSpace> {name: working, aliases: [linear, lin_rec709_scene], bitdepth: 32f, isdata: false}
  - !<ColorSpace>
    name: Project Output
    aliases: [sRGB]
    bitdepth: 32f
    isdata: false
    from_scene_reference: !<ExponentTransform> {value: [0.5, 0.5, 0.5, 1]}
""")
    def convert_config(self,path,*options,ocio=None,exit=0):
        result=self.run_json(args.exe,['convert',path,'--output',self.target,'--size','8','--threads',1,'--json',*options],
                             exit,ocio=ocio)[0]
        validator.validate(result)
        return result
    def convert(self,path,space=None,exit=0):
        before=hashlib.sha256(path.read_bytes()).digest()
        command=['convert',path,'--output',self.target,'--format','png','--size','8x8',
                 '--preset','fast','--ocio-config','ocio://default','--threads',1,'--json']
        if space is not None:command+=['--input-space',space]
        rows=self.run_json(args.exe,command,exit)
        for row in rows:validator.validate(row)
        self.assertEqual(before,hashlib.sha256(path.read_bytes()).digest())
        return rows[0]
    def reject(self,path,space=None):
        result=self.convert(path,space,4)
        self.assertEqual(result['error']['code'],'colour_input_unsupported',result)
        self.assertFalse(self.target.exists())
    def test_icc_auto_independent_reference(self):
        for extension,make in [('png',lambda:png(profile())),('jpg',lambda:jpeg(icc=profile())),('tif',lambda:tiff(icc=profile()))]:
            with self.subTest(extension=extension):
                path=self.fixture('calibrated.'+extension,make())
                probe=self.run_json(args.probe_exe,[path])[0]
                self.assertTrue(probe['icc'],probe)
                expected=(128,128,128) if extension=='jpg' else (64,128,192)
                for actual,value in zip(probe['first'],expected):self.assertAlmostEqual(actual,value/255,places=6)
                result=self.convert(path)
                self.assertEqual(result['colour']['basis'],'embedded_icc')
                self.assertEqual(result['colour']['icc']['intent'],'relative_colorimetric')
                self.assertGreater(result['colour']['icc']['peak_bytes'],0)
                pixels=read_png(self.target)[2]
                expected=tuple(math.floor(255*(12.92*(x/255) if x/255<=.0031308 else 1.055*(x/255)**(1/2.4)-.055)+.5) for x in expected)
                for pixel in pixels:
                    for actual,want in zip(pixel[:3],expected):self.assertLessEqual(abs(actual-want),1)
                encoded=self.target.read_bytes();position=8
                while position+12<=len(encoded):
                    length=struct.unpack_from('>I',encoded,position)[0];tag=encoded[position+4:position+8]
                    payload=encoded[position+8:position+8+length]
                    if tag==b'iCCP':self.assertNotEqual(zlib.decompress(payload[payload.index(0)+2:]),profile(),'source ICC propagated onto transformed RGB')
                    position+=length+12
                self.target.unlink()
    def test_bad_icc_rejected_even_if_decoder_discards(self):
        for extension,data in [('png',png(b'bad')),('jpg',jpeg(icc=b'bad')),('tif',tiff(icc=b'bad')),('empty.tif',tiff(icc=b''))]:
            with self.subTest(extension=extension):self.reject(self.fixture('bad.'+extension,data))
    def test_incomplete_jpeg_icc_sequence(self):
        data=jpeg(icc=profile()).replace(b'ICC_PROFILE\0\1\1',b'ICC_PROFILE\0\1\2')
        path=self.fixture('incomplete.jpg',data)
        self.assertFalse(self.run_json(args.probe_exe,[path])[0]['icc'])
        self.reject(path)
    def test_tiff_icc_tag_all_directory_layouts(self):
        for endian in ('<','>'):
            for big in (False,True):
                for icc in (b'',b'bad'):
                    with self.subTest(endian=endian,big=big,size=len(icc)):
                        self.reject(self.fixture('directory.tif',tiff(icc=icc,endian=endian,big=big)))
    def test_explicit_linear_override_independent_reference(self):
        for extension,data in [('png',png(profile())),('tif',tiff(icc=profile())),('bad.png',png(b'bad'))]:
            with self.subTest(extension=extension):
                self.target=self.root/('out-'+extension+'.png')
                result=self.convert(self.fixture('override.'+extension,data),'linear')
                self.assertTrue(result['ok'],result)
                self.assertTrue(any('bypassed' in warning for warning in result['warnings']))
                # IEC sRGB piecewise encoding of authored linear Rec.709 bytes.
                def srgb(x):return 12.92*x if x<=0.0031308 else 1.055*x**(1/2.4)-0.055
                expected=tuple(math.floor(255*srgb(x/255)+0.5) for x in (64,128,192))
                w,h,pixels=read_png(self.target);self.assertEqual((w,h),(8,8))
                for pixel in pixels:
                    for actual,want in zip(pixel[:3],expected):self.assertLessEqual(abs(actual-want),1)
    def test_unprofiled_rgb_unchanged(self):
        result=self.convert(self.fixture('plain.png',png()))
        self.assertTrue(result['ok'],result)
        self.assertFalse(any('ICC' in warning for warning in result['warnings']))
        self.assertEqual(read_png(self.target)[2],[(64,128,192)]*64)
    def test_cmyk_rejects_auto_and_explicit(self):
        ycck=jpeg(True).replace(b'Adobe\0d\0\0\0\0\0',b'Adobe\0d\0\0\0\0\2')
        for extension,data in [('jpg',jpeg(True)),('ycck.jpg',ycck),('tif',tiff(True)),('icc.tif',tiff(True,profile())),('separated.tif',tiff(True,inkset=2)),('psd',psd()),('separated.psd',psd(7))]:
            for space in (None,'sRGB','linear'):
                with self.subTest(extension=extension,space=space):self.reject(self.fixture('cmyk.'+extension,data),space)
    def test_profiled_cmyk_uses_raw_inks(self):
        ycck=jpeg(True,cmyk_profile(),(128,128,128,255)).replace(b'Adobe\0d\0\0\0\0\0',b'Adobe\0d\0\0\0\0\2')
        for extension,data,linear in [('tif',tiff(True,cmyk_profile()),1-(0+64+128+32)/(4*255)),
                                       ('jpg',jpeg(True,cmyk_profile(),(0,255,255,255)),.75),
                                       ('ycck.jpg',ycck,1-(128*3)/(4*255))]:
            with self.subTest(extension=extension):
                self.target=self.root/('cmyk-out-'+extension+'.png')
                path=self.fixture('profiled.'+extension,data)
                self.reject(path,'sRGB')
                result=self.convert(path)
                self.assertEqual(result['colour']['icc']['model'],'CMYK')
                expected=math.floor(255*(12.92*linear if linear<=.0031308 else 1.055*linear**(1/2.4)-.055)+.5)
                for pixel in read_png(self.target)[2]:
                    for actual in pixel[:3]:self.assertLessEqual(abs(actual-expected),2)
        bad=self.fixture('truncated.jpg',jpeg(True,cmyk_profile())[:-3])
        result=self.run_json(args.exe,['convert',bad,'--output',self.root/'bad.png','--json'],4)[0]
        validator.validate(result);self.assertFalse((self.root/'bad.png').exists())
        no_adobe=jpeg(True,cmyk_profile());no_adobe=no_adobe[:2]+no_adobe[18:]
        self.target=self.root/'no-adobe.png';self.reject(self.fixture('no-adobe.jpg',no_adobe))
    def test_decoder_cmyk_formula_is_not_icc_transform(self):
        path=self.fixture('cmyk.tif',tiff(True))
        normal=self.run_json(args.probe_exe,[path])[0];raw=self.run_json(args.probe_exe,[path,'raw'])[0]
        self.assertEqual(normal['tiff'],'CMYK');self.assertEqual(normal['channels'],['R','G','B'])
        self.assertEqual(raw['channels'],['C','M','Y','K'])
        for actual,value in zip(raw['first'],(0,64,128,32)):self.assertAlmostEqual(actual,value/255,places=6)
        # For these samples, TIFF's (1-C)*(1-K) yields these 8-bit codes.
        for actual,value in zip(normal['first'],(223,167,111)):self.assertAlmostEqual(actual,value/255,places=6)
        path=self.fixture('cmyk.jpg',jpeg(True))
        normal=self.run_json(args.probe_exe,[path])[0];raw=self.run_json(args.probe_exe,[path,'raw'])[0]
        self.assertEqual(normal['jpeg'],'CMYK');self.assertEqual(normal['channels'],['R','G','B'])
        self.assertEqual(raw['channels'],['R','G','B']) # RawColor is ignored for JPEG.
        for value in normal['first']:self.assertAlmostEqual(value,64/255,places=6)
    def test_batch_failure_then_explicit_success(self):
        path=self.fixture('icc.png',png(profile()))
        bad=self.fixture('bad-icc.png',png(b'bad'))
        jobs=[{'id':name,'input':str(bad if name=='auto' else path),'options':{'input_space':space,'ocio_config':'ocio://default'},
               'outputs':[{'path':str(self.root/(name+'.png')),'format':'png','size':[8,8]}]}
              for name,space in [('auto','auto'),('override','linear')]]
        manifest=self.root/'jobs.json';manifest.write_text(json.dumps({'schema_version':1,'jobs':jobs}),encoding='utf-8')
        rows=self.run_json(args.exe,['batch','--manifest',manifest,'--json'],3)
        for row in rows:validator.validate(row)
        results={row['id']:row for row in rows if row['type']=='result'}
        self.assertEqual(results['auto']['error']['code'],'colour_input_unsupported')
        self.assertTrue(results['override']['ok'])
        self.assertFalse((self.root/'auto.png').exists());self.assertTrue((self.root/'override.png').exists())
    def test_gray_and_rgba_independent_reference(self):
        for grey in (False,True):
            for alpha in (False,True):
                for gamma in (1,2):
                    with self.subTest(grey=grey,alpha=alpha,gamma=gamma):
                        self.target=self.root/f'gray-{grey}-{alpha}-{gamma}.png'
                        result=self.convert(self.fixture('input.png',png(profile(grey,gamma),grey,alpha))) if not alpha else self.convert_transparent(self.fixture('input.png',png(profile(grey,gamma),grey,alpha)))
                        self.assertTrue(result['ok'],result)
                        pixels=read_png(self.target)[2]
                        for index,pixel in enumerate(pixels):
                            a=(0,64,128,255)[index%4] if alpha else 255
                            rgb=(128,128,128) if grey else (64,128,192)
                            for value,actual in zip(rgb,pixel[:3]):
                                v=(value/255)**gamma;wanted=0 if a==0 else math.floor(255*(12.92*v if v<=.0031308 else 1.055*v**(1/2.4)-.055)+.5)
                                self.assertLessEqual(abs(actual-wanted),1)
                            if alpha:self.assertEqual(pixel[3],a)
    def convert_transparent(self,path):
        command=['convert',path,'--output',self.target,'--size','8','--background','transparent','--ocio-config','ocio://default','--json']
        rows=self.run_json(args.exe,command)
        for row in rows:validator.validate(row)
        return rows[0]
    def test_icc_budget_and_profile_mismatch(self):
        self.reject(self.fixture('mismatch.png',png(profile(True))))
        path=self.fixture('budget.png',png(profile()))
        result=self.run_json(args.exe,['convert',path,'--output',self.target,'--max-decode-mib','1','--json'],4)[0]
        validator.validate(result);self.assertEqual(result['error']['code'],'decode_limit_exceeded');self.assertFalse(self.target.exists())
        self.reject(self.fixture('expanded-limit.png',png(b'\0'*(4*1024*1024+1))))
    def test_webp_icc_independent_reference(self):
        path=self.root/'calibrated.webp';self.run_json(args.probe_exe,['--write-webp',path])
        data=path.read_bytes();position=12;chunks=[]
        while position+8<=len(data):
            tag=data[position:position+4];length=struct.unpack_from('<I',data,position+4)[0]
            if tag!=b'VP8X':chunks.append(data[position:position+8+length+(length&1)])
            position+=8+length+(length&1)
        def riff_chunk(tag,payload):return tag+struct.pack('<I',len(payload))+payload+b'\0'*(len(payload)&1)
        payload=riff_chunk(b'VP8X',bytes((0x30,0,0,0,7,0,0,7,0,0)))+riff_chunk(b'ICCP',profile())+b''.join(chunks)
        path.write_bytes(b'RIFF'+struct.pack('<I',len(payload)+4)+b'WEBP'+payload)
        result=self.convert_config(path,'--background','transparent',ocio=self.project_config())
        self.assertEqual(result['colour']['basis'],'embedded_icc')
        self.assertEqual(result['colour']['config_basis'],'builtin')
        expected=(137,188,225,128)
        for pixel in read_png(self.target)[2]:
            for actual,wanted in zip(pixel,expected):self.assertLessEqual(abs(actual-wanted),1)
    def test_default_icc_ignores_inherited_config(self):
        config=self.project_config()
        samples=[('rgb.png',png(profile()),(137,188,225)),
                 ('gray.png',png(profile(True),grey=True),(188,188,188)),
                 ('rgb.jpg',jpeg(icc=profile()),(188,188,188)),
                 ('rgb.tif',tiff(icc=profile()),(137,188,225))]
        for name,data,expected in samples:
            for inherited in (None,config):
                with self.subTest(name=name,inherited=inherited is not None):
                    result=self.convert_config(self.fixture(name,data),ocio=inherited)
                    self.assertEqual(result['colour']['basis'],'embedded_icc')
                    self.assertEqual(result['colour']['config_basis'],'builtin')
                    self.assertEqual(result['colour']['ocio_config'],'ocio://default')
                    if name=='rgb.png':self.assertEqual(result['colour']['processing'],'integer-linear-v1')
                    for pixel in read_png(self.target)[2]:
                        for actual,wanted in zip(pixel,expected):self.assertLessEqual(abs(actual-wanted),1)
                    self.target.unlink()
        bad=self.convert_config(self.fixture('bad.png',png(b'bad')),ocio=config,exit=4)
        self.assertEqual(bad['error']['code'],'colour_input_unsupported')
        self.assertFalse(self.target.exists())
    def test_inherited_config_applies_to_exr_and_explicit_input(self):
        config=self.project_config()
        exr=self.root/'frame.exr'
        self.run_json(args.probe_exe,['--write-exr',exr])
        override=self.fixture('override.png',png(profile(gamma=2)))
        for path,options,expected,display,view in [
            (exr,[],(128,128,128),'',''),
            (exr,['--display','Preview','--view','Linear Preview'],(64,64,64),'Preview','Linear Preview'),
            (override,['--input-space','linear'],(128,181,221),'',''),
        ]:
            with self.subTest(path=path.name,view=view):
                result=self.convert_config(path,*options,ocio=config)
                self.assertEqual(result['colour']['config_basis'],'environment')
                self.assertEqual(result['colour']['ocio_config'],str(config))
                self.assertEqual(result['colour']['working_space'],'working')
                self.assertEqual(result['colour']['input_requested'],'linear')
                self.assertEqual(result['colour']['output_space'],'' if display else 'Project Output')
                self.assertEqual(result['colour']['display'],display)
                self.assertEqual(result['colour']['view'],view)
                self.assertNotIn('icc',result['colour'])
                for pixel in read_png(self.target)[2]:
                    for actual,wanted in zip(pixel,expected):self.assertLessEqual(abs(actual-wanted),1)
                self.target.unlink()
    def exr_config(self,version,missing_lut=False):
        # Distinct transforms for display/view, input metadata and override.
        # In v2, the first active view applies only to Tagged Input. Resized
        # pixels reach the display processor in Camera Linear for every input.
        version_settings={1:'',2:'''file_rules:
  - !<Rule> {name: Default, colorspace: Camera Linear}
viewing_rules:
  - !<Rule> {name: Tagged only, colorspaces: [Tagged Input]}
'''}
        rule=', rule: Tagged only' if version==2 else ''
        active_views='[Alternate, Standard, Side]' if version==2 else '[Standard, Alternate, Side]'
        to_reference='to_reference' if version==1 else 'to_scene_reference'
        from_reference='from_reference' if version==1 else 'from_scene_reference'
        preview_transform=('!<FileTransform> {src: missing-preview.cube}' if missing_lut else
                           '!<ExponentTransform> {value: [0.5, 0.5, 0.5, 1]}')
        return self.fixture('exr.ocio',f'''ocio_profile_version: {version}
search_path: .
roles:
  default: Camera Linear
  scene_linear: Camera Linear
{version_settings[version]}displays:
  Secondary:
    - !<View> {{name: Side, colorspace: Camera Linear}}
  Monitor:
    - !<View> {{name: Alternate, colorspace: Camera Linear{rule}}}
    - !<View> {{name: Standard, colorspace: Preview Output}}
active_displays: [Monitor, Secondary]
active_views: {active_views}
colorspaces:
  - !<ColorSpace> {{name: Camera Linear, bitdepth: 32f, isdata: false}}
  - !<ColorSpace>
    name: Tagged Input
    bitdepth: 32f
    isdata: false
    {to_reference}: !<ExponentTransform> {{value: [2, 2, 2, 1]}}
  - !<ColorSpace>
    name: Override Input
    bitdepth: 32f
    isdata: false
    {to_reference}: !<MatrixTransform> {{matrix: [0.5625, 0, 0, 0, 0, 0.5625, 0, 0, 0, 0, 0.5625, 0, 0, 0, 0, 1]}}
  - !<ColorSpace>
    name: Preview Output
    bitdepth: 32f
    isdata: false
    {from_reference}: {preview_transform}
'''.encode())

    def test_custom_exr_automatic_colour(self):
        untagged=self.root/'untagged.exr';tagged=self.root/'tagged.exr';unknown=self.root/'unknown.exr'
        self.run_json(args.probe_exe,['--write-exr',untagged])
        self.run_json(args.probe_exe,['--write-exr',tagged,'Tagged Input'])
        self.run_json(args.probe_exe,['--write-exr',unknown,'Unknown Input'])
        cases=[(untagged,[], 'Camera Linear','format_assumption','Standard',128),
               (tagged,[], 'Tagged Input','metadata','Standard',64),
               (tagged,['--input-space','Override Input'], 'Override Input','explicit','Standard',96),
               (untagged,['--display','Monitor','--view','Standard'], 'Camera Linear','format_assumption','Standard',128),
               (untagged,['--display','Monitor','--view','Alternate'], 'Camera Linear','format_assumption','Alternate',64)]
        for version in (1,2):
            config=self.exr_config(version)
            config_options=[] if version==1 else ['--ocio-config',config]
            for index,(path,options,space,basis,view,expected) in enumerate(cases):
                with self.subTest(version=version,case=index):
                    self.target=self.root/f'v{version}-{index}.png'
                    result=self.convert_config(path,*config_options,*options,ocio=config)
                    self.assertEqual(result['colour']['input_space'],space)
                    self.assertEqual(result['colour']['basis'],basis)
                    self.assertEqual(result['colour']['working_space'],'Camera Linear')
                    self.assertEqual(result['colour']['config_basis'],'environment' if version==1 else 'explicit')
                    self.assertEqual(result['colour']['display'],'Monitor')
                    self.assertEqual(result['colour']['view'],view)
                    self.assertEqual(result['colour']['output_space'],'')
                    if basis=='format_assumption':
                        self.assertEqual(result['colour']['input_requested'],'scene_linear')
                        self.assertTrue(any('scene_linear role (Camera Linear)' in warning for warning in result['warnings']))
                    else:self.assertFalse(any('assumed' in warning for warning in result['warnings']))
                    for pixel in read_png(self.target)[2]:
                        for code in pixel:self.assertLessEqual(abs(code-expected),1)
                    chunks=set(png_chunk_types(self.target))
                    self.assertFalse(chunks & {b'sRGB',b'gAMA',b'cHRM',b'cICP'},chunks)
            self.assertEqual(read_png(self.root/f'v{version}-0.png'),read_png(self.root/f'v{version}-3.png'))
            for path,options in [(unknown,[]),(untagged,['--input-space','linear'])]:
                with self.subTest(version=version,path=path.name):
                    self.target=self.root/'invalid.png'
                    result=self.convert_config(path,'--ocio-config',config,*options,exit=4)
                    self.assertEqual(result['error']['code'],'colour_space_not_found')
                    self.assertFalse(self.target.exists())

    def test_custom_exr_missing_lut(self):
        exr=self.root/'untagged.exr'
        self.run_json(args.probe_exe,['--write-exr',exr])
        for version in (1,2):
            config=self.exr_config(version,missing_lut=True)
            for options in ([],['--display','Monitor','--view','Standard']):
                with self.subTest(version=version,options=options):
                    result=self.convert_config(exr,'--ocio-config',config,*options,exit=4)
                    self.assertEqual(result['colour']['display'],'Monitor')
                    self.assertEqual(result['colour']['view'],'Standard')
                    error=result['outputs'][0]['error']
                    self.assertEqual(error['code'],'colour_failed')
                    self.assertIn('missing-preview.cube',error['message'])
                    self.assertFalse(self.target.exists())

    def test_custom_config_requires_standard_bridge(self):
        config=self.project_config()
        path=self.fixture('custom.png',png(profile()))
        for options in [('--ocio-config',config),('--display','Preview','--view','Standard')]:
            with self.subTest(options=options):
                result=self.convert_config(path,*options,ocio=config,exit=4)
                self.assertEqual(result['error']['code'],'colour_input_unsupported')
                self.assertIn('bridge',result['error']['message'])
        separated=self.fixture('separated.tif',tiff(cmyk=True,icc=cmyk_profile()))
        result=self.convert_config(separated,ocio=config,exit=4)
        self.assertEqual(result['colour']['config_basis'],'environment')
        self.assertEqual(result['error']['code'],'colour_input_unsupported')
        self.assertIn('bridge',result['error']['message'])
        # OIIO infers interop IDs from aliases even when OCIO declares none.
        config.write_text(config.read_text().replace('aliases: [sRGB]','aliases: [sRGB, srgb_rec709_scene]'),encoding='utf-8')
        result=self.convert_config(path,'--ocio-config',config,exit=4)
        self.assertEqual(result['error']['code'],'colour_input_unsupported')
        self.assertIn('bridge',result['error']['message'])
        result=self.convert_config(path,'--ocio-config',self.root/'missing.ocio',exit=4)
        self.assertEqual(result['error']['code'],'colour_config_failed')
        self.assertFalse(self.target.exists())
    def test_declared_bridge_to_distinct_project_linear(self):
        config=self.root/'bridge.ocio'
        config.write_text("""ocio_profile_version: 2
roles:
  scene_linear: project
file_rules:
  - !<Rule> {name: Default, colorspace: project}
displays:
  test:
    - !<View> {name: test, colorspace: srgb_rec709_scene}
colorspaces:
  - !<ColorSpace>
    name: project
    bitdepth: 32f
    isdata: false
    to_scene_reference: !<MatrixTransform> {matrix: [0.5, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]}
  - !<ColorSpace>
    name: srgb_rec709_scene
    aliases: [sRGB]
    bitdepth: 32f
    isdata: false
    to_scene_reference: !<ExponentWithLinearTransform> {gamma: [2.4, 2.4, 2.4, 1], offset: [0.055, 0.055, 0.055, 0]}
""",encoding='utf-8')
        path=self.fixture('bridge.png',png(profile()))
        legacy=config.read_text(encoding='utf-8')
        standard=legacy.replace('colorspace: srgb_rec709_scene','colorspace: Scene Texture').replace(
            'name: srgb_rec709_scene\n    aliases: [sRGB]',
            'name: Scene Texture\n    aliases: [srgb_rec709_scene]\n    interop_id: srgb_rec709_scene')
        project_output=standard+"""  - !<ColorSpace>
    name: Project Output
    aliases: [sRGB]
    bitdepth: 32f
    isdata: false
    from_scene_reference: !<ExponentTransform> {value: [0.5, 0.5, 0.5, 1]}
"""
        cases=[(legacy,'srgb_rec709_scene','srgb_rec709_scene',[],(137,188,225)),
               (standard,'Scene Texture','Scene Texture',[],(137,188,225)),
               (project_output,'Scene Texture','Project Output',[],(128,181,221)),
               (project_output,'Scene Texture','',['--display','test','--view','test'],(137,188,225))]
        for content,bridge,output,options,expected in cases:
            with self.subTest(bridge=bridge,output=output):
                config.write_text(content,encoding='utf-8')
                result=self.convert_config(path,'--ocio-config',config,*options,ocio=self.project_config())
                self.assertEqual(result['colour']['config_basis'],'explicit')
                self.assertEqual(result['colour']['ocio_config'],str(config))
                self.assertEqual(result['colour']['input_space'],bridge)
                self.assertEqual(result['colour']['working_space'],'project')
                self.assertEqual(result['colour']['output_space'],output)
                for pixel in read_png(self.target)[2]:
                    for actual,wanted in zip(pixel,expected):self.assertLessEqual(abs(actual-wanted),1)
                self.target.unlink()
    def test_associated_tiff_alpha_and_orientation(self):
        path=self.fixture('associated.tif',tiff(icc=profile(),associated=True,orientation=6))
        result=self.convert_transparent(path);self.assertTrue(result['ok'],result)
        for pixel in read_png(self.target)[2]:
            for actual,wanted in zip(pixel,(137,188,225,128)):self.assertLessEqual(abs(actual-wanted),1)
    def test_icc_orientation_independent_reference(self):
        values=[(x*31,y*29,(x+y)*11) for y in range(8) for x in range(8)]
        data=bytes(component for pixel in values for component in pixel)
        result=self.convert(self.fixture('orientation.tif',tiff(icc=profile(),orientation=6,sample_pixels=data)))
        self.assertTrue(result['ok'],result)
        for index,pixel in enumerate(read_png(self.target)[2]):
            y,x=divmod(index,8);source=values[(7-x)*8+y]
            for actual,value in zip(pixel,source):
                linear=value/255;wanted=math.floor(255*(12.92*linear if linear<=.0031308 else 1.055*linear**(1/2.4)-.055)+.5)
                self.assertLessEqual(abs(actual-wanted),1)
    def test_presence_scanner_headers(self):
        # Scanner unit tests: synthetic RIFF headers need not decode as images.
        def riff(chunks):return b'RIFF'+struct.pack('<I',4+len(chunks))+b'WEBP'+chunks
        samples=[(b'',False),(b'not an image',False),(png(),False),(jpeg(),False),
                 (tiff(),False),(riff(b'VP8 '+struct.pack('<I',1)+b'x\0'),False),
                 (riff(b'VP8 '+struct.pack('<I',1)+b'x\0ICCP'+b'\0'*4),True),
                 (b'\x89PNG\r\n\x1a\n'+struct.pack('>I',0xffffffff)+b'junk',False),
                 (b'\xff\xd8\xff\xe2\0\1junk',False)]
        for data,expected in samples:
            with self.subTest(data=data[:12]):
                path=self.fixture('container.bin',data)
                self.assertEqual(self.run_json(args.probe_exe,['--presence',path])[0]['icc'],expected)
    def test_presence_probe_repeated(self):
        # Every launch must succeed: these are independent assertions, not
        # retries that discard a missing response. Exercise exit-time flushing.
        path=self.fixture('empty.bin',b'')
        for index in range(50):
            with self.subTest(index=index):
                self.assertEqual(self.run_json(args.probe_exe,['--presence',path]),[{'icc':False}])
    def test_subprocess_diagnostics(self):
        for code,stdout,reason in [(0,'','no JSON records'),(0,'not-json','invalid JSON'),(7,'','7 != 0')]:
            with self.subTest(code=code,stdout=stdout):
                response=subprocess.CompletedProcess([],code,stdout,'diagnostic stderr')
                with mock.patch.object(subprocess,'run',return_value=response):
                    with self.assertRaises(AssertionError) as caught:self.run_json('fake-probe',['--presence','empty.bin'])
                message=str(caught.exception)
                for text in (reason,'fake-probe','--presence','empty.bin',f'returncode={code}',f'stdout={stdout!r}',"stderr='diagnostic stderr'"):
                    self.assertIn(text,message)

if __name__=='__main__':
    faulthandler.dump_traceback_later(90,repeat=False)
    try:
        unittest.main(argv=[__file__,*remaining],verbosity=2)
    finally:
        faulthandler.cancel_dump_traceback_later()

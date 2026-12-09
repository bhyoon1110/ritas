"""Raman's supplied 2026-12-09 A4 template, bound to editable report evidence.

Only layout/branding come from the reference. No sample results or instructions
are copied. Exact position matches are a display grouping, not phase assignment.
"""
from collections import defaultdict
from html import escape
from pathlib import Path
import re

from reportlab.lib.utils import ImageReader

from . import renderers as r
from . import pptx_tables
from .ftir_compact import _lines
from .traceability import values_and_refs

VERSION = 'raman-a4-20261209'
SIZE = (9906000, 6858000)
ASSETS = Path(__file__).with_name('assets') / 'raman-20261209'


def enabled(document):
    return document.traceability.get('reportLayout') == VERSION


def initialize(document, payload):
    document.traceability['reportLayout'] = VERSION
    colors = {}
    graphs = payload.get('reportGraphs') or [dict(id='current-graph', viewerFigure=payload.get('viewerFigure') or payload.get('figure') or {})]
    for graph in graphs:
        palette = {}
        for trace in graph.get('viewerFigure', {}).get('data', []):
            if not (trace.get('meta') or {}).get('rist_sample_parent'):
                continue
            color = (trace.get('line') or {}).get('color', '')
            if re.fullmatch(r'#[0-9a-fA-F]{6}', str(color)):
                palette[str(trace.get('name') or '')] = color[1:]
        colors[graph['id']] = palette
    document.traceability['ramanTemplateColors'] = colors


def picture(sid, name, rid, box, crop=''):
    x, y, w, h = map(int, box)
    return (f'<p:pic><p:nvPicPr><p:cNvPr id="{sid}" name="{escape(name, quote=True)}"/>'
            '<p:cNvPicPr/><p:nvPr/></p:nvPicPr><p:blipFill>'
            f'<a:blip r:embed="{rid}"/>{crop}<a:stretch><a:fillRect/></a:stretch></p:blipFill>'
            f'<p:spPr><a:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="{w}" cy="{h}"/></a:xfrm>'
            '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr></p:pic>')


class Page:
    def __init__(self, title, *, kind, section=None, figure=None, cover=False):
        self.shapes, self.media = [], []
        self.rels = r._pptx_slide_rels()
        self.meta = dict(kind=kind, sectionId=section, figureId=figure, bindings={}, tables={})
        self.image('Template POSCO background', ASSETS/('cover.jpg' if cover else 'body.jpeg'),
                   (0, 0, *SIZE) if cover else (0, 0, SIZE[0], 659027), fit=False,
                   crop='' if cover else '<a:srcRect b="88460"/>')
        if not cover:
            self.image('Template RIST logo', ASSETS/'logo.png', (68429, 6630826, 489993, 147717), fit=False)
            self.text('Slide title', title, (262011, 90000, 8450000, 480000), 2200, bold=True)
            self.text('Experiment label', 'Raman', (9010832, 240000, 700000, 250000), 1100, color='FFFFFF')

    def text(self, name, text, box, size=1200, *, refs=None, color='163642', bold=False, fill=None, align='left'):
        x,y,w,h=map(int,box)
        from ahn.report_traceability import fitted_size
        size=fitted_size(str(text),w-(140000 if fill else 0),h-(140000 if fill else 0),size)
        self.shapes.append(r._pptx_shape(len(self.shapes)+2, name, x=x,y=y,cx=w,cy=h,
            text=str(text).split('\n'), font_size=size, color=color, bold=bold, fill=fill,
            line='D6E1E6' if fill else None, inset=70000 if fill else 0,
            align=align, line_spacing_pct=105000, space_after_pts=0))
        if refs: self.meta['bindings'][name] = refs

    def image(self, name, path, box, *, fit=True, crop=''):
        path=Path(path)
        if not path.is_file(): raise FileNotFoundError('보고서 그래프 파일을 찾을 수 없습니다: '+name)
        x,y,w,h=box
        if fit:
            iw,ih=ImageReader(str(path)).getSize(); scale=min(w/iw,h/ih)
            x+=(w-iw*scale)/2; y+=(h-ih*scale)/2; w,h=iw*scale,ih*scale
        rid='rId'+str(len(self.media)+2)
        media='raman-'+('asset-'+path.name if path.parent==ASSETS else str(len(self.media))+'-'+re.sub('[^a-zA-Z0-9_.-]','_',path.name))
        self.media.append((media,path))
        self.rels=self.rels.replace('</Relationships>', f'<Relationship Id="{rid}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="../media/{media}"/></Relationships>')
        self.shapes.append(picture(len(self.shapes)+2,name,rid,(x,y,w,h),crop))

    def table(self, name, columns, entries, box, widths, *, font=1000):
        # entries are (cell strings, authoritative field references).
        x,y,w,h=map(int,box)
        widths=[round(w*v) for v in widths]; widths[-1]+=w-sum(widths)
        rows=[]
        heights=[max(240000, max(len(str(cell).split('\n')) for cell in columns)*140000+60000)]
        heights += [max(250000,max(len(str(cell).split('\n')) for cell in cells)*140000+70000) for cells,_ in entries]
        # NBSP keeps blank cells visually empty without LibreOffice inheriting
        # the theme's larger empty-run font and growing the table beyond its frame.
        for i,cells in enumerate([columns]+[cells for cells,_ in entries]):
            rows.append((heights[i],[pptx_tables.table_cell(text=(str(cell) if str(cell).strip() else '\u00a0').split('\n'),
                fill='163642' if i==0 else 'FFFFFF',line='D6E1E6',font_size=font,
                color='FFFFFF' if i==0 else '243B53',bold=i==0,inset=35000,
                line_spacing_pct=100000,space_after_pts=0).replace('</a:p>',f'<a:endParaRPr lang="ko-KR" sz="{font}"/></a:p>') for cell in cells]))
        self.shapes.append(pptx_tables.table_frame(len(self.shapes)+2,name,x,y,widths,rows))
        self.meta['tables'][name]=[refs for _,refs in entries]
        return sum(heights)

    def link(self, label, filename, box):
        rid='rIdLink'+str(len(self.shapes))
        self.rels=self.rels.replace('</Relationships>',f'<Relationship Id="{rid}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" Target="{filename}" TargetMode="External"/></Relationships>')
        self.text(label,label+' ↗',box,1100,color='137B8D',align='center',fill='F5F9FB')
        self.shapes[-1]=self.shapes[-1].replace('</a:rPr>',f'<a:hlinkClick r:id="{rid}"/></a:rPr>')

    def result(self):
        return dict(xml=r._pptx_frame(self.shapes,show_master=False,background='FFFFFF'),rels=self.rels,
                    media=self.media,editing=self.meta,size=SIZE)


def cover(document):
    v,refs=values_and_refs(document)
    p=Page('',kind='title',cover=True)
    p.text('Report title',document.title,(928688,2450000,8048625,1100000),3200,refs=['title'],color='32659D',bold=True,align='center')
    p.text('Cover requester','의뢰자: '+v.get('client','')+' '+v.get('requester',''),
           (928688,3700000,8048625,650000),2000,refs=refs.get('client',[])+refs.get('requester',[]),color='32659D',align='center')
    p.text('Cover completionDate',v.get('completionDate',''),(813265,5787494,5000000,400000),1300,refs=['completionDate'])
    return p.result()


def wrapped(value, width):
    return '\n'.join(_lines(str(value),width))


def table_entries(section, columns, widths):
    if not section or not section.table: return []
    result=[]
    for i,row in enumerate(section.table.rows):
        result.append(([wrapped(row[col] if col<len(row) else '',widths[j]) for j,col in enumerate(columns)],
                       [[f'section/{section.section_id}/rows/{i}/{col}'] for col in columns]))
    return result


def chunks(entries, height):
    out=[]; used=380000
    for entry in entries:
        n=max(len(cell.split('\n')) for cell in entry[0])
        # Continue unusually long author text without dropping the row identity.
        step=max(1,(height-450000)//140000)
        for start in range(0,n,step):
            cells=['\n'.join(cell.split('\n')[start:start+step] or cell.split('\n')[:1]) for cell in entry[0]]
            cost=max(250000,max(len(c.split('\n')) for c in cells)*140000+70000)
            if out and used+cost>height:
                yield out; out=[]; used=380000
            out.append((cells,entry[1])); used+=cost
    if out: yield out


def information(document):
    v,refs=values_and_refs(document)
    sec=document.section('experiment_conditions')
    entries=table_entries(sec,list(range(len(sec.table.columns))) if sec and sec.table else [],[6,15,15])
    if sec and sec.table and sec.table.columns==['대상','항목','값'] and all(row[0]=='공통' for row in sec.table.rows):
        entries=table_entries(sec,[1,2],[19,19]); columns=['항목','값']; widths=[.5,.5]
    else:
        columns=sec.table.columns if sec and sec.table else ['항목','값']; widths=[1/len(columns)]*len(columns)
    pages=list(chunks(entries,3000000)) or [[]]
    for n,items in enumerate(pages):
        p=Page('의뢰정보 및 실험조건'+(' (계속)' if n else ''),kind='raman-information',section='experiment_conditions')
        p.text('Request heading','의뢰정보',(457200,800000,5000000,300000),1500,bold=True,color='137B8D')
        p.text('Request frame','',(457200,1164104,8988552,1517904),fill='F8FAFC')
        keys=[('requestNumber','의뢰번호'),('analysisPeriod','시험기간'),('sampleNames','시료 정보'),
              ('receivedDate','접수일'),('requester','의뢰자'),('experimentCode','실험코드'),
              ('completionDate','완료일'),('analyst','시험자'),('equipmentName','사용 장비')]
        for i,(key,label) in enumerate(keys):
            p.text('Trace '+key,label+'\n'+wrapped(v.get(key,''),24),(658368+i//3*2953512,1260000+i%3*455000,2679192,430000),1100,refs=refs.get(key))
        p.text('Conditions heading','실험조건',(457200,2916936,5700000,292608),1500,bold=True,color='137B8D')
        p.table('Conditions',columns,items,(457200,3294302,5750000,3000000),widths)
        p.text('Environment heading','실험환경',(6492240,2916936,2953512,292608),1500,bold=True,color='137B8D')
        for i,(key,label) in enumerate([('measuredDate','측정일'),('environment','측정 환경'),('preparation','시료 전처리')]):
            p.text('Trace '+key,label+'\n'+wrapped(v.get(key,''),21),(6492240,3294302+i*950000,2953512,900000),1100,refs=refs.get(key),fill='F8FAFC')
        yield p.result()


def peak_groups(document, prefix):
    sec=document.section(prefix+'raman_peaks'); samples=document.section(prefix+'raman_samples')
    entries=table_entries(sec,[0,2,3,1],[6,5,5,10])
    if not entries: return []
    names={row[0] for row in samples.table.rows} if samples and samples.table else {row[0] for row in sec.table.rows}
    positions=defaultdict(set)
    for row in sec.table.rows: positions[row[2]].add(row[0])
    common={key for key,value in positions.items() if len(names)>1 and value==names}
    # Do not average distinct intensities or infer an arbitrary peak tolerance.
    shared=[item for item,row in zip(entries,sec.table.rows) if row[2] in common]
    unique=[item for item,row in zip(entries,sec.table.rows) if row[2] not in common]
    if shared and unique: return [('주요 Peak · 공통 위치',shared),('샘플별 고유 Peak',unique)]
    return [('주요 Peak',entries)]


def result_blocks(document,prefix):
    blocks=[]
    for title,entries in peak_groups(document,prefix):
        blocks += [('peaks',title,part) for part in chunks(entries,1950000)]
    section=document.section(prefix+'raman_ratios')
    if section and section.table:
        for start in range(0,len(section.table.rows),2):
            pair=[]
            for i in range(start,min(start+2,len(section.table.rows))):
                refs=[[f'section/{section.section_id}/rows/{i}/{c}'] for c in range(5)]
                pair.append((section.table.rows[i],refs))
            if any(len(''.join(row))>180 or any('\n' in value for value in row) for row,_ in pair):
                entries=[([wrapped(value,6 if c!=4 else 5) for c,value in enumerate(row)],refs) for row,refs in pair]
                blocks += [('ratio-table','피크 비율 (Peak Ratio)',part) for part in chunks(entries,1950000)]
            else:
                blocks.append(('ratio','피크 비율 (Peak Ratio)',pair))
    return blocks


def results(document):
    figures=list(document.figures)
    from .direct_edit import body_refs
    for index,figure in enumerate(figures):
        prefix='' if index==0 else f'graph-{index+1}-'
        blocks=result_blocks(document,prefix)
        groups=[]; group=[]; used=0
        for block in blocks:
            cost=1450000 if block[0]=='ratio' else 790000+sum(max(250000,max(len(c.split('\n')) for c in entry[0])*140000+70000) for entry in block[2])
            if group and used+cost>4100000: groups.append(group); group=[]; used=0
            group.append(block); used+=cost
        if group or not groups: groups.append(group)
        sid=figure.caption_slot if len(figures)>1 else 'interpretation'
        note_sections=[document.section(sid)]
        # A revised summary is intentional analyst content, never silently omit it.
        if index==0:
            note_sections += [sec for sec in document.sections if sec.section_id in
                              {'summary','key_findings','qc_notes','narrative','interpretation'}
                              and sec.section_id!=sid and (sec.source=='user' or sec.section_id=='interpretation')]
        text='\n\n'.join(text for sec in note_sections if sec for text in sec.paragraphs+sec.bullets)
        note_refs=[ref for sec in note_sections if sec for ref in body_refs(document,sec.section_id)]
        note_lines=_lines(text,58)
        notes=[note_lines[i:i+5] for i in range(0,len(note_lines),5)] or [[]]
        count=max(len(groups),len(notes))
        sample=document.section(prefix+'raman_samples')
        plural=sample and sample.table and len(sample.table.rows)>1
        for part in range(count):
            p=Page(('Raman spectra' if plural else 'Raman spectrum')+(' (계속)' if part else ''),kind='raman-results',section=sid,figure=figure.figure_id)
            p.text('Graph title',figure.title,(305132,820000,5200000,300000),1500,bold=True)
            p.image(figure.title,figure.path,(270000,1160000,5200000,3790000))
            p.link('그래프 확인하기','report.html',(884790,5063885,1908000,288000))
            p.link('Raw Data 연결','raw_data.xlsx',(2905822,5063885,1908000,288000))
            y=850000
            for bi,(kind,title,content) in enumerate(groups[part] if part<len(groups) else []):
                p.text('Heading '+str(bi),title,(5650000,y,4040000,260000),1400,bold=True,color='137B8D'); y+=350000
                if kind in {'peaks','ratio-table'}:
                    cols=['시료','Position\n(cm⁻¹)','Intensity\n(a.u.)','Assignment / 피크명'] if kind=='peaks' else ['시료','비율명','분자','분모','강도비']
                    widths=[.23,.21,.20,.36] if kind=='peaks' else [.18,.2,.23,.23,.16]
                    y+=p.table('Peaks '+str(bi),cols,content,(5650000,y,4040000,1950000),widths)+100000
                else:
                    for ri,(row,refs) in enumerate(content):
                        x=5650000+ri*2070000
                        color=document.traceability.get('ramanTemplateColors',{}).get(figure.figure_id,{}).get(row[0],'137B8D')
                        p.text('Ratio frame '+str(bi)+'-'+str(ri),'',(x,y,1970000,1010000),fill='F8FAFC')
                        p.text('Ratio sample '+str(bi)+'-'+str(ri),'시료: '+wrapped(row[0],14),(x+80000,y+60000,1810000,270000),1000,refs=refs[0],color=color)
                        p.text('Ratio name '+str(bi)+'-'+str(ri),wrapped(row[1],11),(x+80000,y+350000,1100000,300000),1000,refs=refs[1],bold=True)
                        p.text('Ratio value '+str(bi)+'-'+str(ri),row[4],(x+1230000,y+350000,650000,300000),1600,refs=refs[4],bold=True,color=color)
                        p.text('Ratio formula '+str(bi)+'-'+str(ri),'계산식 · '+wrapped(row[2]+' / '+row[3],25),(x+80000,y+680000,1810000,300000),800,refs=refs[2]+refs[3])
                    y+=1100000
            if not blocks:
                p.text('No peaks','표시한 피크 또는 선택한 비율이 없습니다.',(5650000,1200000,4040000,450000),1200)
            p.text('Notes heading','특이사항',(288000,5399322,4608000,252000),1400,bold=True,color='137B8D')
            p.text('Raman interpretation','\n'.join(notes[part] if part<len(notes) else []),(288000,5720000,9200000,800000),1100,refs=note_refs,fill='F8FAFC')
            yield p.result()


def payloads(document):
    return [cover(document),*information(document),*results(document)]


def added_page(document,title,lines,font):
    p=Page(title,kind='added')
    p.text('Content text','\n'.join(lines),(500000,1000000,8900000,5100000),min(font,1800))
    return p.result()

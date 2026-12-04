"""Loopback Spectrum fixture; optional private source is never committed."""
import json, os, shutil, socket, sys
from pathlib import Path
root=Path(sys.argv[1])
for key,sub in [('RIST_STORAGE_ROOT','storage'),('RIST_ERROR_ARCHIVE_ROOT','errors'),('RIST_USAGE_LOG_ROOT','usage')]:os.environ[key]=str(root/sub)
os.environ['RIST_AUTH_ENABLED']='false'
from app import ahn_web,tem_report_editor
from app.storage import atomic_write_json
from ahn.ppt_report import build_pptx
from ahn.tests.test_ppt_report import _base_project
from PIL import Image
import uvicorn
app=ahn_web.create_tem_preview_app()
workspace=ahn_web.tem_history.new_workspace(app.state.settings)
inputs=workspace/'input';inputs.mkdir(parents=True);source=inputs/'point.docx'
if os.getenv('RIST_TEST_POINT_DOCX'):shutil.copyfile(os.environ['RIST_TEST_POINT_DOCX'],source)
else:
    from docx import Document
    from docx.shared import Inches
    doc=Document();image=root/'anchor.png';Image.new('RGB',(640,480),'gray').save(image);doc.add_picture(str(image),width=Inches(3))
    table=doc.add_table(rows=1,cols=12)
    for c,v in zip(table.rows[0].cells,['Spectrum Label','C','O','Si','Cl','Ti','Fe','Ni','Cu','Nb','Total','Project Path']):c.text=v
    for i in range(12):
        for c,v in zip(table.add_row().cells,[f'Spectrum {i+1}','39.20','','','','2.48','','','1.58','56.74','100.00','Project 1/Specimen 1/Site']):c.text=v
        image=root/f'graph-{i}.png';Image.new('RGB',(640,240),(60+i*8,100,160)).save(image);doc.add_picture(str(image),width=Inches(4))
    doc.save(source)
project=_base_project(inputs);project['eds_reports']=[dict(path='point.docx',file_name='point.docx',title='Nb Point',sample_name='Nb',analysis_type='POINT')]
job=ahn_web._create_ahn_job(inputs,workspace,None,app.state.settings,owner_user_id='test-author');job.output_dir.mkdir();build_pptx(project,job.pptx_path)
atomic_write_json(job.analysis_path,project);manifest={'summary':{'edsReportCount':1},'pptx':'tem-report.pptx'};atomic_write_json(job.manifest_path,manifest)
tem_report_editor.prepare_review(job,manifest)
if job.review_error:raise RuntimeError(job.review_error)
ahn_web._build_package(job.output_dir,job.package_path);ahn_web._set_job_state(job,status='completed',manifest=manifest)
@app.get('/api/v1/auth/me')
def me():return {'userId':'test-author','projects':['TEM'],'roles':[]}
@app.get('/api/v1/requests')
def requests():return {'items':[]}
sock=socket.socket();sock.bind(('127.0.0.1',0))
print(json.dumps({'port':sock.getsockname()[1],'jobId':job.job_id,'pptx':str(job.pptx_path),'pdf':str(job.output_dir/'tem-report.pdf')}),flush=True)
uvicorn.Server(uvicorn.Config(app,log_level='warning')).run(sockets=[sock])

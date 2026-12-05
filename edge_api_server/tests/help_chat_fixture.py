"""Loopback-only workspace fixture; isolated storage and no live LIMS/SSO."""
import json,os,socket,sys
from pathlib import Path
root=Path(sys.argv[1]);os.environ['RIST_STORAGE_ROOT']=str(root);os.environ['RIST_AUTH_ENABLED']='false'
from app.path_bootstrap import add_project_package_paths
add_project_package_paths()
from app.preview_web import create_preview_app
from app.xrd_workbench.integration import router
from app.report_editor import editor_page
from fastapi.responses import HTMLResponse
import uvicorn
app=create_preview_app();app.include_router(router);app.state.xrd_workbench_enabled=True
def fixture_editor(kind):
    def edit():
        return HTMLResponse(editor_page('/api/v1/'+kind+'/report/jobs','test',project='FT-IR' if kind == 'ftir' else kind.upper()))
    return edit
for kind in ('ftir', 'raman', 'tem'):
    app.add_api_route('/api/v1/'+kind+'/report/jobs/test/edit',fixture_editor(kind),methods=['GET'])
    # These isolated fixture jobs take precedence over the production job lookup.
    app.router.routes.insert(0,app.router.routes.pop())
@app.get('/account')
def account():return HTMLResponse('<html><head><meta charset="utf-8"></head><body><h1>내 계정</h1><button id=logout>로그아웃</button></body></html>')
@app.get('/api/v1/auth/me')
def me():return {'userId':'test','projects':['FTIR','RAMAN','TEM','XRD'],'roles':[]}
sock=socket.socket();sock.bind(('127.0.0.1',0));print(json.dumps({'port':sock.getsockname()[1]}),flush=True)
uvicorn.Server(uvicorn.Config(app,log_level='warning')).run(sockets=[sock])

"""부하 때 uvicorn 이 띄우는 앱. 대상의 앱 그대로이고, DB 연결에 이름표만 붙인다."""
from sqlalchemy import event

from targets.newsfeed.load import APP_NAME  # targets.newsfeed 가 대상 폴더를 import 경로에 넣으므로 app 보다 앞이다
from app.db import engine
from app.main import app  # noqa: F401  uvicorn 이 읽는다


@event.listens_for(engine.sync_engine, "do_connect")
def _name_connection(dialect, record, cargs, cparams):
    # 이 이름으로 앱의 연결만 골라 끊는다. 대상의 앱은 이름을 적지 않는다
    cparams["server_settings"] = {"application_name": APP_NAME}

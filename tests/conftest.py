import os
import tempfile

_tmp = tempfile.mkdtemp(prefix="alpsync-test-")
os.environ.setdefault("ALPSYNC_DATA_DIR", _tmp)
os.environ.setdefault("ALPSYNC_DATABASE_URL",
                      "sqlite:///" + os.path.join(_tmp, "test.db"))
os.environ.setdefault("ALPSYNC_ALLOW_HOST_OVERRIDE", "1")
os.environ.setdefault("ALPSYNC_SCHEDULER", "0")
os.environ.setdefault("ALPSYNC_ADMIN_USER", "admin")
os.environ.setdefault("ALPSYNC_ADMIN_PASSWORD", "senha-admin-teste")
os.environ.setdefault("ALPSYNC_DOMAIN", "alpsync.xyz")

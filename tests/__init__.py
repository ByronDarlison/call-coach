import os
import tempfile

# Tests never touch your real calls, token or settings.
os.environ["CALL_COACH_HOME"] = tempfile.mkdtemp(prefix="call-coach-test-")
os.environ.pop("CALL_COACH_CALLS_INDEX", None)
os.environ.pop("TYPESAFE_API_KEY", None)
# Even on macOS, tests never hold a real display-sleep assertion.
os.environ["CALL_COACH_CAFFEINATE_BIN"] = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "fakes", "caffeinate"
)

# Call prep also stays inside synthetic test records.
os.environ["CALL_COACH_CLIENTS_DIR"] = os.path.join(
    os.environ["CALL_COACH_HOME"], "clients"
)

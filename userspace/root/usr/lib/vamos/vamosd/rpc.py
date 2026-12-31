import inspect
import json
import re
from collections.abc import Callable, Mapping
from typing import Any

# a minimal implementation of json-rpc 2.0 https://www.jsonrpc.org/specification

JSONRPC_VERSION = "2.0"
JsonDict = dict[str, Any]

# JSON-RPC 2.0 error codes. The app matches on codes, never on messages. Registry: docs/vamosd.md.
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601  # also: no program provides the method
INVALID_PARAMS = -32602
SERVER_ERROR = -32000  # the method failed; the message is for people
BUSY = -32001  # busy lock; data {"reason"}
NOT_AUTHORIZED = -32002  # the app is not paired with the device
PAIRING_MODE_OFF = -32003  # Bluetooth pairing needs pairing mode (hold the button)
PAIRING_NOT_CONFIRMED = -32004  # Bluetooth is bonded, but the pairing was not confirmed on the device: forget the bond and pair again
NOT_ALLOWED = -32005  # the app's role does not allow the method


class RpcError(Exception):
  """A failure with a stable JSON-RPC error code and optional structured data."""

  def __init__(self, code: int, message: str, data: Any = None):
    super().__init__(message)
    self.rpc_code, self.rpc_data = code, data


def error_object(error: BaseException, default: int = SERVER_ERROR) -> JsonDict:
  code = getattr(error, "rpc_code", default)
  value: JsonDict = {"code": code if isinstance(code, int) else default, "message": str(error)}
  data = getattr(error, "rpc_data", None)
  if data is not None:
    value["data"] = data
  return value

MethodMap = Mapping[str, Callable[..., Any]]
Validator = Callable[[Any], bool]


# *** param validators ***

def boolean(v: Any) -> bool:
  return isinstance(v, bool)

def regex(pattern: str) -> Validator:
  p = re.compile(pattern, re.ASCII)
  return lambda v: isinstance(v, str) and p.fullmatch(v) is not None

def one_of(*choices: Any) -> Validator:
  return lambda v: any(type(v) is type(c) and v == c for c in choices)

def either(*validators: Validator) -> Validator:
  return lambda v: any(validator(v) for validator in validators)

def list_of(validator: Validator) -> Validator:
  return lambda v: isinstance(v, list) and all(validator(x) for x in v)

def dict_of(key: Validator, value: Validator) -> Validator:
  return lambda v: isinstance(v, dict) and all(key(k) and value(x) for k, x in v.items())


class Dispatcher(dict[str, Callable[..., Any]]):
  """Every param of every method must have a validator, all input is rejected by default."""

  def __setitem__(self, name: str, fn: Callable[..., Any]) -> None:
    raise TypeError("register methods with add_method")

  def add_method(self, f: Callable[..., Any] | None = None, *, method_name: str | None = None, **validators: Validator):
    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
      method = method_name or getattr(fn, '__name__', repr(fn))
      sig = inspect.signature(fn)
      if set(sig.parameters) != set(validators):
        raise TypeError(f"{method}: params {sorted(sig.parameters)} need exactly one validator each, got {sorted(validators)}")

      def validated(*args, **kwargs):
        for k, v in sig.bind(*args, **kwargs).arguments.items():
          if not validators[k](v):
            raise TypeError(f"invalid param: {k}")
        return fn(*args, **kwargs)

      super(Dispatcher, self).__setitem__(method, validated)
      return fn
    return decorator(f) if f is not None else decorator


def dumps_result(request_id: Any, result: Any) -> str:
  return json.dumps({"jsonrpc": JSONRPC_VERSION, "id": request_id, "result": result})


def dumps_error(request_id: Any, message: str, code: int = SERVER_ERROR) -> str:
  return json.dumps({
    "jsonrpc": JSONRPC_VERSION,
    "id": request_id,
    "error": {"code": code, "message": message},
  })


def dumps_exception(request_id: Any, error: BaseException) -> str:
  return json.dumps({"jsonrpc": JSONRPC_VERSION, "id": request_id, "error": error_object(error)})


def loads(raw: str | bytes) -> JsonDict:
  if isinstance(raw, bytes):
    raw = raw.decode()
  data = json.loads(raw)
  if not isinstance(data, dict):
    raise ValueError("message must be a JSON object")
  return data


def is_call(msg: JsonDict) -> bool:
  return "method" in msg


def _invoke(fn: Callable[..., Any], params: Any) -> Any:
  if params is None:
    return fn()
  if isinstance(params, dict):
    return fn(**params)
  if isinstance(params, (list, tuple)):
    return fn(*params)
  raise TypeError("params must be a list, object, or omitted")


def handle_dict(raw: str | bytes | JsonDict, methods: MethodMap) -> JsonDict:
  try:
    msg = raw if isinstance(raw, dict) else loads(raw)
  except (TypeError, ValueError, UnicodeDecodeError):
    return {"jsonrpc": JSONRPC_VERSION, "id": None, "error": {"code": PARSE_ERROR, "message": "parse error"}}

  if not is_call(msg):
    raise ValueError("not a call")

  req_id = msg.get("id")
  name = msg.get("method")
  if not isinstance(name, str):
    return {"jsonrpc": JSONRPC_VERSION, "id": req_id, "error": {"code": INVALID_REQUEST, "message": "invalid request"}}

  try:
    fn = methods[name]
  except KeyError:
    return {"jsonrpc": JSONRPC_VERSION, "id": req_id, "error": {"code": METHOD_NOT_FOUND, "message": f"method not found: {name}"}}

  try:
    return {"jsonrpc": JSONRPC_VERSION, "id": req_id, "result": _invoke(fn, msg.get("params"))}
  except TypeError as e:
    return {"jsonrpc": JSONRPC_VERSION, "id": req_id, "error": {"code": INVALID_PARAMS, "message": str(e)}}
  except Exception as e:
    return {"jsonrpc": JSONRPC_VERSION, "id": req_id, "error": error_object(e)}


def handle(raw: str | bytes | JsonDict, methods: MethodMap) -> str:
  return json.dumps(handle_dict(raw, methods))

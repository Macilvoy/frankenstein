from __future__ import annotations
from pathlib import Path
from types import MappingProxyType
from core.config.loader import ConfigError, load_config, validate_config
from .authorization import CredentialAuthorizationError, CredentialAuthorizationRequest
_FIELDS={"user":{"credential_id","requester_id","requester_kind","operation","role","harness"},"project":{"project_id","credential_id","operation","role","harness"},"task":{"task_id","project_id","credential_id","operation","role","harness"},"harness":{"harness","credential_id","operation","role"}}
class ExactMatchCredentialPolicy:
 def __init__(self,layer,rules): self.layer=layer; self.rules=tuple(MappingProxyType(dict(r)) for r in rules)
 def authorize(self,request):
  if not isinstance(request,CredentialAuthorizationRequest): return False
  return any(all(getattr(request,k,None)==v for k,v in rule.items()) for rule in self.rules)
def credential_policies_from_data(data):
 try:
  validate_config(data,"credential-authorization-policy"); result={}
  for layer in ("user","project","task","harness"):
   rules=data["layers"][layer]["allow"]; checked=[]
   for rule in rules:
    required = _FIELDS[layer]
    if not isinstance(rule, dict) or set(rule) != required: raise ValueError()
    if any(not isinstance(value, str) or not value.strip() for value in rule.values()): raise ValueError()
    if layer=="project" and not rule.get("project_id"): raise ValueError()
    if layer=="task" and not rule.get("task_id"): raise ValueError()
    checked.append(rule)
   result[layer+"_policy"]=ExactMatchCredentialPolicy(layer,checked)
  return result
 except (ConfigError,KeyError,TypeError,ValueError):
  raise CredentialAuthorizationError("Credential authorization policy is invalid or incomplete.") from None
def load_credential_policies(path: str | Path):
 try: return credential_policies_from_data(load_config(path,"credential-authorization-policy"))
 except ConfigError: raise CredentialAuthorizationError("Credential authorization policy is unavailable or invalid.") from None

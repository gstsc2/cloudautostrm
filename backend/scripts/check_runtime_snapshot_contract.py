"""Compare the actual Python builder with typed, non-test Go field reads."""
import ast
import json
import os
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
SERVICES = ROOT / "backend/app/services"
# Admin diagnostics and acknowledgement only. Any change needs explicit review.
TELEMETRY_ONLY_ALLOWLIST = {
    "app_version", "webdav_allow_proxy_fallback", "license_generation", "pan123_transport",
    "guangya_transport", "quark_m3u8_policy", "edge_nodes",
}


def function(path, name):
    source = ast.parse((SERVICES / path).read_text("utf8"))
    return next(n for n in ast.walk(source) if isinstance(n, ast.FunctionDef) and n.name == name)


def python_keys():
    uds = "uds_control_service.py"
    fields = function("routing_v2/policy_store.py", "snapshot_fields")
    base = next(n.value for n in fields.body if isinstance(n, ast.Assign) and
                isinstance(n.targets[0], ast.Name) and n.targets[0].id == "fields")
    local = function("edge_gateway/runtime.py", "local_snapshot_fields")
    added = [n.slice for n in ast.walk(local) if isinstance(n, ast.Subscript) and
             isinstance(n.ctx, ast.Store) and isinstance(n.value, ast.Name) and n.value.id == "fields"]
    version = function(uds, "_finalize_snapshot_versioning")
    envelope = next(n.value for n in version.body if isinstance(n, ast.Return))
    build = function(uds, "build_runtime_snapshot")
    body = next(n.args[0] for n in ast.walk(build) if isinstance(n, ast.Call)
                and isinstance(n.func, ast.Name) and n.func.id == "_finalize_snapshot_versioning")
    keys = [ast.literal_eval(k) for k in base.keys + added]
    for obj in (envelope, body):
        for key, val in zip(obj.keys, obj.values):
            if key is not None:
                keys.append(ast.literal_eval(key))
            elif isinstance(val, ast.DictComp):
                keys.extend(ast.literal_eval(val.generators[0].iter))
            elif ast.unparse(val) not in {"local_snapshot_fields(sdb)", "snap_body"}:
                raise ValueError(f"Unknown snapshot expansion at line {val.lineno}")
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate snapshot keys")
    return set(keys)


# go/types distinguishes RuntimeSnapshot from identically named fields on
# ResolveSpecRequest, ReverseProxyTarget, etc. Never count tests or comments.
GO = r'''
package main
import ("encoding/json";"go/ast";"go/parser";"go/token";"go/types";"go/importer";
        "os";"io";"reflect";"strings";"path/filepath")
type pkg struct{Dir,ImportPath,Export string; GoFiles []string; Standard bool}
func main(){
 packages:=map[string]pkg{}
 dec:=json.NewDecoder(os.Stdin)
 for {var p pkg; err:=dec.Decode(&p);if err==io.EOF{break};if err!=nil{panic(err)};packages[p.ImportPath]=p}
 fs:=token.NewFileSet()
 imp:=importer.ForCompiler(fs,"gc",func(path string)(io.ReadCloser,error){return os.Open(packages[path].Export)})
 cfg:=types.Config{Importer:imp}
 keys:=map[string]int{}
 reads:=map[string]int{}
 echoes:=map[string]int{}
 const name="cloudautostrm/core-go/internal/config"
 for path,p:=range packages{
  if !strings.HasPrefix(path,"cloudautostrm/core-go/"){continue}
  files:=[]*ast.File{}
  writes:=map[ast.Expr]bool{}
  for _,f:=range p.GoFiles{
   tree,err:=parser.ParseFile(fs,filepath.Join(p.Dir,f),nil,0);if err!=nil{panic(err)}
   files=append(files,tree)
   ast.Inspect(tree,func(n ast.Node)bool{
    discard:=func(expr ast.Expr){
     ast.Inspect(expr,func(n ast.Node)bool{if e,ok:=n.(ast.Expr);ok{writes[e]=true};return true})
    }
    switch a:=n.(type){
    case *ast.AssignStmt:
     for i,lhs:=range a.Lhs{
      writes[ast.Unparen(lhs)]=true
      if id,ok:=ast.Unparen(lhs).(*ast.Ident);ok && id.Name=="_" && i<len(a.Rhs){discard(a.Rhs[i])}
     }
    case *ast.IncDecStmt: writes[ast.Unparen(a.X)]=true
    case *ast.ValueSpec:
     for i,id:=range a.Names{if id.Name=="_" && i<len(a.Values){discard(a.Values[i])}}
    }
    return true
   })
  }
  info:=&types.Info{Selections:map[*ast.SelectorExpr]*types.Selection{}}
  mod,err:=cfg.Check(path,fs,files,info);if err!=nil{panic(err)}
  if path==name{
   s:=mod.Scope().Lookup("RuntimeSnapshot").Type().Underlying().(*types.Struct)
   for i:=0;i<s.NumFields();i++{
    if !s.Field(i).Exported(){continue}
    k:=strings.Split(reflect.StructTag(s.Tag(i)).Get("json"),",")[0]
    if k=="-"{continue}
    if k==""{panic("missing tag "+s.Field(i).Name())}
    if _,exists:=keys[k];exists{panic("duplicate tag "+k)}
    keys[k]=i
   }
  }
  for node,sel:=range info.Selections{
   if writes[node] || sel.Kind()!=types.FieldVal{continue}
   t:=sel.Recv();if ptr,ok:=t.(*types.Pointer);ok{t=ptr.Elem()}
   if t.String()==name+".RuntimeSnapshot"{
    if filepath.Base(fs.Position(node.Pos()).Filename)=="admin_server.go"{echoes[sel.Obj().Name()]++}else{reads[sel.Obj().Name()]++}
   }
  }
 }
 mod,err:=imp.Import(name);if err!=nil{panic(err)}
 s:=mod.Scope().Lookup("RuntimeSnapshot").Type().Underlying().(*types.Struct)
 for k,i:=range keys{
  field:=s.Field(i).Name();keys[k]=reads[field]
  if keys[k]==0 && echoes[field]>0{keys[k]=-1}
 }
 json.NewEncoder(os.Stdout).Encode(keys)
}
'''


def go_reads():
    with tempfile.TemporaryDirectory() as temp:
        helper = Path(temp) / "contract.go"
        helper.write_text(GO, encoding="utf8")
        env = dict(os.environ, CGO_ENABLED="0")
        env.setdefault("GOCACHE", str(Path(tempfile.gettempdir()) / "cas-contract-go"))
        opts = dict(cwd=ROOT / "core-go", env=env, check=True, stdout=subprocess.PIPE)
        deps = subprocess.run(["go", "list", "-export", "-deps", "-json=Dir,ImportPath,Export,GoFiles",
                               "./cmd/cloudautostrm-dataplane"], **opts)
        return json.loads(subprocess.run(["go", "run", str(helper)], input=deps.stdout, **opts).stdout)


if __name__ == "__main__":
    keys, reads = python_keys(), go_reads()
    unused = sorted(k for k, count in reads.items() if count == 0)
    echoes = {k for k, count in reads.items() if count == -1}
    print(f"Python={len(keys)} Go={len(reads)} Python-only={sorted(keys - reads.keys())} "
          f"Go-only={sorted(reads.keys() - keys)} unused={unused} telemetry_only={sorted(echoes)}")
    raise SystemExit(int(not keys or keys != reads.keys() or bool(unused) or echoes != TELEMETRY_ONLY_ALLOWLIST))

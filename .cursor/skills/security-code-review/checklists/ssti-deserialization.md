# SSTI and insecure deserialization

In-scope when untrusted data is interpreted as a template, expression, or object graph that can run code, instantiate unexpected types, or change identity/role fields. Literal reflection of `{{...}}` without evaluation is not SSTI (it may still be XSS).

## Sinks to grep

**Python:** `jinja2.Template(`, `from_string`, `Environment` with attacker template text, `render_template_string`, `mako`, `tornado.template`, `pickle.loads`, `shelve`, `marshal.loads`, `yaml.load(` without `SafeLoader`, `yaml.unsafe_load`, `jsonpickle`, `dill`, `cloudpickle`.

**Node/TS:** `ejs.render`/`compile` of user input, `handlebars.compile`, `pug.render`, `nunjucks.renderString`, `vm.runInNewContext`, `serialize-javascript` misuse, `node-serialize`, `unserialize(`, `js-yaml.load` with a custom untrusted schema.

**PHP:** `eval` of templates, Twig `createTemplate` / string loader of user input, Smarty string templates, `unserialize(`, `phar://` on uploaded files, Laravel `serializesModels` on attacker-controlled queued payloads.

**Shell / other:** `envsubst` of user files, `gotpl`, Helm/Jinja in CI, Java `ObjectInputStream` / XStream / Jackson default typing, Ruby `Marshal.load` / `YAML.load`.

## What makes it exploitable

- **SSTI:** user input becomes template *source* (or a template name that escapes the template root), not just a substituted value. Even "logic-less" engines can escalate if helpers or includes are exposed. Sandboxes that still expose `os`, `config`, or `self` are insufficient.
- **Deserialization:** the app unpacks attacker bytes into objects (`pickle`, `unserialize`, Java/`BinaryFormatter`, YAML object tags, Jackson polymorphic typing). A gadget or magic method (`__reduce__`, `__wakeup`, `__destruct`) runs during load. Signed or encrypted blobs still count if the key is in the repo, in a world-readable config, or derived from a guessable secret.
- JSON into a dict, or YAML with `SafeLoader` and no custom constructors, is usually not this class.

## Safe localhost verification

- SSTI: prove evaluation with two different arithmetic expressions that return different numbers (so you are not looking at a coincidence or a literal echo). Stop there if evaluation is already enough to argue RCE on that engine; do not drop a post-exploitation payload. If you need a side effect, write a lab canary file, then delete it.
- Deserialization: first show that attacker-controlled bytes reach the decoder. If you need impact, use the smallest typed object that changes a lab-only field or that runs a benign `__reduce__` writing a canary — only in the local lab, never a public gadget-chain generator against a non-lab target.
- Client-side Vue/Angular/Mustache is XSS, not SSTI. Record it under the XSS checklist only if it can take over an admin.

## Fix pattern

- Treat templates as code: ship them in the repo; do not compile user-supplied template strings. If users must customize, use a strict sandbox with no attribute escape and no include of absolute paths — or a non-Turing template language.
- Never `pickle`/`unserialize`/Java-native-deserialize untrusted data. Prefer JSON with an explicit schema, or HMAC-signed payloads whose key is not attacker-reachable.
- For YAML, use safe loaders and disable custom tags. For Jackson/.NET, disable polymorphic type handling from attacker input.
- Rotate any signing key that lived next to the vulnerable decoder.

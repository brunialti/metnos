"""Follow the person's text from Metnos input contracts to literal comparisons.

The same analysis runs on the base and candidate. Its inputs describe where
text enters the product and which Python operations can carry it to a comparison.
"""
from collections import defaultdict, deque
from dataclasses import dataclass
import ast
from functools import lru_cache
import hashlib
from pathlib import Path
import re
from re import _constants as regex, _parser


# Source expressions at the HTTP, channel and runtime input boundaries.
INPUT_CONTRACTS = (
    ('richiesta HTTP JSON', 'http_routes_agent.py', '_preprocess_turn', "body.get('query')"),
    ('richiesta HTTP multipart', 'http_routes_agent.py', '_preprocess_turn', "form.get('query')"),
    ('richiesta HTTP multipart', 'http_routes_agent.py', '_preprocess_turn', "form.get('text')"),
    ('testo del modulo HTTP', 'http_routes_agent.py', 'dialog_submit', "form.get(var)"),
    ('messaggio sul canale dopo il ritorno anticipato dei callback', 'channels/daemon.py', '_handle_message_scoped', 'msg.text'),
    ('richiesta al runtime, attraversa il worker HTTP', 'agent_runtime.py', 'run_turn', 'user_query'),
    ('clausola dalla richiesta prima della pianificazione', 'engine/dispatch.py', 'run_turn',
     "str((runtime_ctx or {}).get('user_query_raw') or query)"),
    ('richiesta originale inoltrata al ponte amministrativo', 'system/admin.py', '_invoke_impl', 'request_text'),
    ('richiesta originale conservata dal motore', 'engine/dispatch.py', 'run_turn', 'query'),
)

FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
STRING_TRANSFORMS = {'casefold', 'lower', 'upper', 'strip', 'lstrip', 'rstrip',
                     'removeprefix', 'removesuffix'}
STRING_SPLITS = {'split', 'rsplit', 'splitlines'}
COLLECTIONS = {'builtins.list', 'builtins.tuple', 'builtins.set',
               'builtins.frozenset', 'builtins.sorted', 'builtins.iter'}
RE_MATCH = {'match', 'search', 'fullmatch', 'findall', 'finditer', 'split', 'sub', 'subn'}
SAFE_BUILTINS = {'isinstance', 'issubclass', 'len', 'bool', 'int', 'float',
                 'format', 'repr', 'range', 'enumerate', 'zip', 'hasattr',
                 'min', 'max', 'all', 'any', 'sum', 'round', 'ord', 'chr'}
INPUT_PROTOCOL = 'metnos.input_protocol'
WORD = re.compile(r'[^\W\d_]', re.UNICODE)


@lru_cache(maxsize=16384)
def regex_has_word(pattern):
    """Only regex literal tokens, excluding escapes, ranges and group names."""
    try:
        tree = _parser.parse(pattern, 0)
    except (ValueError, OverflowError, RecursionError, re.error):
        return False

    def check(nodes):
        for op, value in nodes:
            if op is regex.LITERAL and chr(value).isalpha():
                return True
            if op in (regex.SUBPATTERN, regex.MAX_REPEAT, regex.MIN_REPEAT,
                      regex.ASSERT, regex.ASSERT_NOT, regex.ATOMIC_GROUP) and check(
                          value[-1] if isinstance(value, tuple) else value):
                return True
            if op is regex.BRANCH and any(check(branch) for branch in value[1]):
                return True
            # IN ranges and class alternatives carry characters, not words.
        return False

    return check(tree)


@dataclass(frozen=True)
class Sink:
    literals: object
    text: object
    site: ast.AST
    kind: str


class SourceFile:
    def __init__(self, path, source):
        self.path = path
        self.module = path.removesuffix('.py').replace('/', '.').removesuffix('.__init__')
        self.tree = ast.parse(source, filename=path)
        self.nodes = tuple(ast.walk(self.tree))
        self.parents = {child: parent for parent in self.nodes for child in ast.iter_child_nodes(parent)
                        if not isinstance(child, (ast.expr_context, ast.operator, ast.unaryop, ast.cmpop, ast.boolop))}
        self.scope = {self.tree: self.tree}
        self.bindings = defaultdict(set)
        self.imports = defaultdict(set)
        self.functions = defaultdict(set)
        self.arguments = {}
        for node in self.nodes:
            if node is self.tree or node not in self.parents:
                continue
            parent = self.parents[node]
            scope = parent if isinstance(parent, (*FUNCTION, ast.ClassDef)) else self.scope[parent]
            self.scope[node] = scope
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                self.bindings[scope].add(node.id)
            if isinstance(node, FUNCTION):
                args = node.args
                parameters = [*args.posonlyargs, *args.args, *args.kwonlyargs]
                self.arguments[node] = parameters
                self.bindings[node].update(arg.arg for arg in parameters)
                if args.vararg:
                    self.bindings[node].add(args.vararg.arg)
                if args.kwarg:
                    self.bindings[node].add(args.kwarg.arg)
                if not isinstance(node, ast.Lambda):
                    self.bindings[scope].add(node.name)
                    self.functions[scope, node.name].add(node)
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                package = self.module if path.endswith('/__init__.py') else self.module.rpartition('.')[0]
                for alias in node.names:
                    if isinstance(node, ast.ImportFrom):
                        prefix = package.split('.') if node.level else []
                        if node.level > 1:
                            prefix = prefix[:1 - node.level]
                        qualified = '.'.join([*filter(None, [*prefix, node.module]), alias.name])
                    else:
                        qualified = alias.name if alias.asname else alias.name.split('.', 1)[0]
                    name = alias.asname or alias.name.split('.', 1)[0]
                    self.bindings[scope].add(name)
                    self.imports[scope, name].add(qualified.removeprefix('runtime.'))

    def qualname(self, at):
        names = []
        scope = self.scope[at]
        while scope is not self.tree:
            names.append(getattr(scope, 'name', '<lambda>'))
            scope = self.scope[scope]
        return '.'.join(reversed(names)) or '<module>'

    def binding(self, at, name):
        scope = self.scope[at]
        while name not in self.bindings[scope] and scope is not self.tree:
            scope = self.scope[scope]
            if isinstance(scope, ast.ClassDef):
                scope = self.scope[scope]
        return scope, name


class TextProvenance:
    def __init__(self, sources, *, require_origins=False):
        self.files = {path: SourceFile(path, source) for path, source in sources.items()}
        self.modules = {file.module: file for file in self.files.values()}
        self.owner = {node: file for file in self.files.values() for node in file.scope}
        self.previous = defaultdict(set)
        self.sinks = []
        self.escapes = defaultdict(set)
        self.technical_access = {}
        self.protocol_literals = {}
        self.uncertain = defaultdict(set)
        self.sources = {}
        self.lookups = []
        self.regex_calls = []
        self.signatures = {}
        self.invocations = {}
        self.summaries = {}
        self.summarizing = set()
        self.recursive_summaries = set()
        for file in self.files.values():
            self.collect(file)
        self.mark_origins(contract for contract in INPUT_CONTRACTS
                          if require_origins or contract[1] in self.files)
        self.links_lookups()
        self.human = self.forward(self.sources)
        transfers = {node: 1 for node, values in self.uncertain.items()
                     if any(value in self.human for value in values)}
        for node in self.invocations:
            if node in self.human:
                continue
            if any(value in self.human for value in self.prereqs(node, True)):
                transfers[node] = 1
        self.possible = self.forward(transfers) | self.human
        self.link_regex()

    def edge(self, target, *prior):
        self.previous[target].update(node for node in prior if node is not None)

    def assign(self, file, target, value):
        if isinstance(target, (ast.Tuple, ast.List)):
            for i, element in enumerate(target.elts):
                item = (value, 'field', i) if isinstance(value, (ast.Tuple, ast.List, ast.Call, ast.Subscript)) else value
                self.assign(file, element, item)
        elif isinstance(target, ast.Name):
            self.edge(file.binding(target, target.id), value)
        elif isinstance(target, ast.Subscript):
            self.edge((target.value, 'keys'), target.slice)
            if isinstance(target.value, ast.Name):
                self.edge((file.binding(target.value, target.value.id), 'keys'), target.slice)
                self.edge((file.binding(target.value, target.value.id), 'values'), value)
            if isinstance(target.slice, ast.Constant):
                self.edge((target.value, 'field', target.slice.value), value)
                if isinstance(target.value, ast.Name):
                    self.edge((file.binding(target.value, target.value.id), 'field', target.slice.value), value)
        elif isinstance(target, ast.Attribute):
            self.uncertain[target].add(value)

    def qualified(self, file, node):
        if isinstance(node, ast.Name):
            binding = file.binding(node, node.id)
            names = file.imports.get(binding, ())
            if len(names) == 1:
                return next(iter(names))
            if not names and binding[1] not in file.bindings[binding[0]]:
                return f'builtins.{node.id}'
        if isinstance(node, ast.Attribute):
            head = self.qualified(file, node.value)
            return f'{head}.{node.attr}' if head else None
        return None

    def imported(self, qualified):
        if qualified is None:
            return None
        module, _, symbol = qualified.rpartition('.')
        file = self.modules.get(module)
        return (file, (file.tree, symbol)) if file and symbol in file.bindings[file.tree] else None

    def call_target(self, file, expression):
        binding = file.binding(expression, expression.id) if isinstance(expression, ast.Name) else None
        defs = file.functions.get(binding, ())
        imported = self.imported(self.qualified(file, expression))
        if imported:
            file, binding = imported
            defs = file.functions.get(binding, ())
        if len(defs) == 1:
            return file, next(iter(defs))
        return None

    def collect(self, file):
        for node in file.nodes:
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                binding = file.binding(node, node.id)
                imported = self.imported(self.qualified(file, node))
                self.edge(node, imported[1] if imported else binding)
            elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr, ast.AugAssign)) and node.value is not None:
                for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                    self.assign(file, target, node.value)
                if isinstance(node, ast.AnnAssign):
                    self.declare_protocol(file, node)
            elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
                imported = self.imported(self.qualified(file, node))
                if imported:
                    self.edge(node, imported[1])
                else:
                    self.uncertain[node].add(node.value)
            elif isinstance(node, ast.Return):
                self.edge((file.scope[node], 'return'), node.value)
            elif isinstance(node, FUNCTION):
                positional = node.args.posonlyargs + node.args.args
                for arg, default in zip(positional[len(positional) - len(node.args.defaults):], node.args.defaults):
                    self.edge((node, arg.arg), default)
                for arg, default in zip(node.args.kwonlyargs, node.args.kw_defaults):
                    if default is not None:
                        self.edge((node, arg.arg), default)
                if isinstance(node, ast.Lambda):
                    self.edge((node, 'return'), node.body)
            elif isinstance(node, (ast.Await, ast.Starred, ast.FormattedValue)):
                self.edge(node, node.value)
            elif isinstance(node, ast.IfExp):
                self.edge(node, node.body, node.orelse)
            elif isinstance(node, ast.BoolOp):
                self.edge(node, *node.values)
            elif isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.BitOr, ast.Mod)):
                self.edge(node, node.left, node.right)
            elif isinstance(node, ast.JoinedStr):
                self.edge(node, *node.values)
            elif isinstance(node, ast.Dict):
                self.edge((node, 'keys'), *(key for key in node.keys if key is not None))
                self.edge((node, 'values'), *node.values)
                for key, value in zip(node.keys, node.values):
                    if isinstance(key, ast.Constant):
                        self.edge((node, 'field', key.value), value)
                    elif key is None:
                        self.edge((node, 'keys'), (value, 'keys'))
            elif isinstance(node, (ast.List, ast.Tuple, ast.Set)):
                self.edge((node, 'keys'), *node.elts)
                self.edge((node, 'values'), *node.elts)
                for i, element in enumerate(node.elts):
                    self.edge((node, 'field', i), element)
            elif isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
                self.edge((node, 'keys'), node.elt)
                self.edge((node, 'values'), node.elt)
            elif isinstance(node, ast.DictComp):
                self.edge((node, 'keys'), node.key)
                self.edge((node, 'values'), node.value)
            elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
                self.assign(file, node.target, (node.iter, 'keys'))
            elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
                if isinstance(node.slice, ast.Slice):
                    self.edge(node, node.value)
                else:
                    self.lookups.append((node, node.value, node.slice, None))
            elif isinstance(node, ast.Compare):
                for left, op, right in zip([node.left, *node.comparators], node.ops, node.comparators):
                    if isinstance(op, (ast.Eq, ast.NotEq)):
                        self.sinks.extend([Sink(left, right, node, 'uguaglianza'), Sink(right, left, node, 'uguaglianza')])
                    elif isinstance(op, (ast.In, ast.NotIn)):
                        self.sinks.append(Sink((right, 'key-or-text'), left, node, 'appartenenza o sottostringa'))
                        self.sinks.append(Sink(left, right, node, 'appartenenza inversa o sottostringa'))
            elif isinstance(node, ast.Call):
                self.call(file, node)

    def call(self, file, node):
        qualified = self.qualified(file, node.func)
        args = node.args
        attr = node.func.attr if isinstance(node.func, ast.Attribute) else ''
        receiver = node.func.value if isinstance(node.func, ast.Attribute) else None
        if qualified == 'builtins.input':
            self.sources[node] = 1
            return
        if qualified and qualified.startswith('re.'):
            if attr in RE_MATCH or qualified.split('.')[-1] in RE_MATCH:
                kind = qualified.split('.')[-1]
                parameters = ('pattern', 'repl', 'string') if kind in {'sub', 'subn'} else ('pattern', 'string')
                bound = dict(zip(parameters, args)) | {kw.arg: kw.value for kw in node.keywords}
                if 'pattern' in bound and 'string' in bound:
                    self.regex_calls.append((node, bound['pattern'], bound['string'], False))
                if kind in {'split', 'findall', 'finditer'} and 'string' in bound:
                    self.edge((node, 'items'), bound['string'])
                if kind in {'sub', 'subn'} and 'string' in bound:
                    self.edge(node, bound['string'])
                return
            if qualified == 're.compile':
                pattern = args[0] if args else next((kw.value for kw in node.keywords if kw.arg == 'pattern'), None)
                self.edge((node, 'pattern'), pattern)
                return
            if qualified == 're.escape' and args:
                self.edge(node, args[0])
                return
        if qualified in COLLECTIONS and args:
            self.edge((node, 'keys'), (args[0], 'keys'), args[0])
            self.edge((node, 'values'), (args[0], 'keys'), args[0])
            return
        if qualified in {'builtins.str', 'unicodedata.normalize'} and args:
            self.edge(node, args[-1])
            return
        if qualified == 'builtins.getattr' and len(args) >= 2:
            self.technical_access[node] = args[1]
            self.uncertain[node].add(args[0])
            if len(args) > 2:
                self.edge(node, args[2])
            return
        if attr in {'startswith', 'endswith', '__contains__'} and args:
            self.sinks.extend([Sink((args[0], 'key-or-text'), receiver, node, attr),
                               Sink(receiver, args[0], node, attr)])
            return
        if attr in STRING_TRANSFORMS:
            self.edge(node, receiver)
            return
        if attr in STRING_SPLITS:
            self.edge((node, 'items'), receiver)
            return
        if attr == 'join' and args:
            self.edge(node, (args[0], 'keys'))
            return
        if attr == 'replace' and args:
            self.edge(node, receiver)
            return
        if attr in {'get', 'getall', 'pop', 'setdefault'} and args:
            self.lookups.append((node, receiver, args[0], args[1] if len(args) > 1 else None))
            return
        if attr in RE_MATCH:
            text_index = 1 if attr in {'sub', 'subn'} else 0
            text = args[text_index] if len(args) > text_index else next(
                (kw.value for kw in node.keywords if kw.arg == 'string'), None)
            if text is not None:
                self.regex_calls.append((node, (receiver, 'pattern'), text, True))
            if text is not None and attr in {'split', 'findall', 'finditer'}:
                self.edge((node, 'items'), text)
            if text is not None and attr in {'sub', 'subn'}:
                self.edge(node, text)
            # A local user-defined .match could have another contract.
            return
        if attr in {'keys', 'values'} and not args:
            self.edge((node, 'keys'), (receiver, attr))
            return
        destination = self.call_target(file, node.func)
        if destination:
            callee, function = destination
            parameters = callee.arguments[function]
            pos = len(function.args.posonlyargs) + len(function.args.args)
            bound = {parameter.arg: value for value, parameter in zip(args[:pos], parameters[:pos])}
            names = {param.arg for param in parameters}
            for kw in node.keywords:
                if kw.arg in names:
                    bound[kw.arg] = kw.value
                else:
                    self.escapes[node].add(kw.value)
            for value in args[pos:]:
                self.escapes[node].add(value)
            for name, value in bound.items():
                self.edge((function, name), value)
            positional = function.args.posonlyargs + function.args.args
            defaults = {arg.arg: value for arg, value in zip(
                positional[len(positional) - len(function.args.defaults):], function.args.defaults)}
            defaults.update((arg.arg, value) for arg, value in zip(
                function.args.kwonlyargs, function.args.kw_defaults) if value is not None)
            self.invocations[node] = (function, names, defaults | bound)
        elif qualified not in {f'builtins.{x}' for x in SAFE_BUILTINS}:
            values = [*args, *(kw.value for kw in node.keywords)]
            if receiver is not None:
                values.append(receiver)
            if isinstance(node.func, (ast.Call, ast.Subscript, ast.IfExp)):
                self.escapes[node].update(values)
            self.uncertain[node].update(values)

    def links_lookups(self):
        for node, table, key, default in self.lookups:
            field = key.value if isinstance(key, ast.Constant) else None
            if field is not None:
                self.edge(node, (table, 'field', field), default)
            else:
                self.edge(node, (table, 'values'), default)
            self.sinks.append(Sink((table, 'keys'), key, node, 'ricerca in tabella'))

    def prereqs(self, node, include_uncertain=False):
        yield from self.local_prereqs(node, include_uncertain)
        invocation = node if isinstance(node, ast.Call) else node[0] if (
            isinstance(node, tuple) and len(node) >= 2 and node[1] != 'key-or-text') else None
        if invocation in self.invocations:
            function, parameters, values = self.invocations[invocation]
            projection = node[1:] if invocation is not node else ()
            for value in self.return_sources(function, parameters, projection, include_uncertain):
                slot = value[0] if isinstance(value, tuple) and isinstance(value[0], tuple) else value
                if isinstance(slot, tuple) and slot[0] is function and slot[1] in parameters:
                    arg = values.get(slot[1])
                    if arg is not None:
                        yield (arg, *value[1:]) if slot is not value else arg
                else:
                    yield value

    def return_sources(self, function, parameters, projection, include_uncertain):
        key = function, projection, include_uncertain
        if key in self.summaries:
            return self.summaries[key]
        if key in self.summarizing:
            # A cycle makes every summary on this path depend on its caller.
            self.recursive_summaries.update(self.summarizing)
            return ()
        self.summarizing.add(key)
        file = self.owner[function]
        result = set()
        visited = set()
        pending = [((function, 'return'), *projection) if projection else (function, 'return')]
        while pending:
            node = pending.pop()
            if node in visited:
                continue
            visited.add(node)
            base = node
            while isinstance(base, tuple):
                if base[0] is function and base[1] in parameters:
                    break
                base = base[0]
            if (isinstance(base, tuple) or node in self.sources or isinstance(base, ast.Constant)
                    or (base is not function and file.scope.get(base) is not function)):
                result.add(node)
            else:
                pending.extend(self.prereqs(node, include_uncertain))
        self.summarizing.remove(key)
        if key not in self.recursive_summaries:
            self.summaries[key] = result
        return result

    def local_prereqs(self, node, include_uncertain=False):
        yield from self.previous.get(node, ())
        if include_uncertain:
            yield from self.uncertain.get(node, ())
        if not isinstance(node, tuple) or len(node) < 2:
            return
        base, lane, *details = node
        if isinstance(base, (ast.Module, *FUNCTION, ast.ClassDef)):
            return  # a lexical binding or function result, not a projection
        if lane == 'key-or-text':
            yield base, 'keys'
            yield base
        elif lane in {'keys', 'values', 'field', 'pattern'}:
            if lane != 'pattern' and (base, 'items') in self.previous:
                yield base, 'items'
            # The same projection follows aliases and one-level records.
            sources = self.previous.get(base, ())
            if base in self.invocations:
                return  # the return summary already applied the projection
            if include_uncertain and lane != 'field':
                sources = {*sources, *self.uncertain.get(base, ())}
            for prev in sources:
                if isinstance(prev, ast.Constant):
                    continue
                if isinstance(prev, tuple) and isinstance(prev[0], tuple):
                    continue  # bounded one-level projections through aliases
                yield (prev, lane, *details)

    def forward(self, seeds, *, include_uncertain=False):
        # Propagate origin classes along data edges and along projections that
        # actually occur in this tree. Each (value, origin) is visited once.
        needed = set(self.previous) | {p for values in self.previous.values() for p in values}
        if include_uncertain:
            needed.update(self.uncertain)
            needed.update(p for values in self.uncertain.values() for p in values)
        needed.update(seeds)
        needed.update(node for sink in self.sinks for node in (sink.text, sink.literals))
        needed.update(node for _, pat, matched, _ in self.regex_calls for node in (pat, matched))
        needed.update((value, lane) for values in self.escapes.values()
                      for value in values for lane in ('keys', 'values'))
        queue = deque(needed)
        reverse = defaultdict(set)
        while queue:
            node = queue.popleft()
            for prior in self.prereqs(node, include_uncertain):
                reverse[prior].add(node)
                if prior not in needed:
                    needed.add(prior)
                    queue.append(prior)
        found = defaultdict(int, seeds)
        todo = deque(seeds)
        while todo:
            node = todo.popleft()
            for target in reverse.get(node, ()):
                value = found[target] | found[node]
                if value != found[target]:
                    found[target] = value
                    todo.append(target)
        return {node: bits for node, bits in found.items() if bits}

    def ancestors(self, node):
        pending, seen = [node], set()
        while pending:
            item = pending.pop()
            if item not in seen:
                seen.add(item)
                yield item
                pending.extend(self.prereqs(item))

    def link_regex(self):
        for call, pattern, matched, compiled in self.regex_calls:
            if compiled and not any(isinstance(n, ast.expr) for n in self.prereqs(pattern)):
                # Name indirection often holds the Pattern; reach its producer.
                if not any(isinstance(n, ast.Constant) for n in self.ancestors(pattern)):
                    continue
            self.sinks.append(Sink(pattern, matched, call, 'regex'))

    def mark_origins(self, mapping):
        for bit, (label, path, function, expression) in enumerate(mapping, start=0):
            file = self.files.get(path)
            if file is None:
                raise ValueError(f'Provenienza mancante ({label}): {path}')
            matches = [node for node in file.nodes if isinstance(node, ast.expr)
                       and getattr(file.scope.get(node), 'name', '') == function
                       and ast.unparse(node) == expression]
            if not matches:
                raise ValueError(f'Provenienza mancante ({label}): {path} {function} {expression}')
            for node in matches:
                self.sources[node] = self.sources.get(node, 0) | 1 << bit

    def declare_protocol(self, file, declaration):
        """Use the declaration on the actual grammar; a table declares its keys."""
        annotation = declaration.annotation
        if (not isinstance(annotation, ast.Subscript)
                or self.qualified(file, annotation.value) != 'typing.Annotated'
                or not isinstance(annotation.slice, ast.Tuple)
                or not any(isinstance(part, ast.Constant) and part.value == INPUT_PROTOCOL
                           for part in annotation.slice.elts[1:])):
            return
        value = declaration.value
        if isinstance(value, ast.Dict):
            tokens = value.keys
        elif isinstance(value, (ast.List, ast.Set, ast.Tuple)):
            tokens = value.elts
        elif isinstance(value, ast.Call) and self.qualified(file, value.func) == 're.compile':
            tokens = value.args[:1]
        else:
            tokens = (value,)
        self.protocol_literals.update((token, declaration.target) for token in tokens
                                      if isinstance(token, ast.Constant) and isinstance(token.value, str))

    def protocol_declarations(self):
        for literal, target in self.protocol_literals.items():
            yield self.finding(literal, target, 'dichiarazione', INPUT_PROTOCOL)

    def literal_sites(self, start, *, pattern=False):
        """Resolve conditions, tables and compiled patterns to their source strings."""
        pending, seen = [start], set()
        while pending:
            node = pending.pop()
            if node in seen:
                continue
            seen.add(node)
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if WORD.search(node.value) and (not pattern or regex_has_word(node.value)):
                    yield node
            if pattern and isinstance(node, ast.JoinedStr):
                static = ''.join(v.value if isinstance(v, ast.Constant) else '(?:)' for v in node.values)
                if regex_has_word(static):
                    yield from (part for part in node.values if isinstance(part, ast.Constant)
                                and WORD.search(part.value))
                pending.extend(v for v in node.values if isinstance(v, ast.FormattedValue))
            else:
                pending.extend(self.prereqs(node))

    def findings(self):
        uses = defaultdict(set)
        for sink in self.sinks:
            if sink.text in self.human:
                role = 'segnalato'
            elif sink.text in self.possible:
                role = 'opaco'
            else:
                continue
            for literal in self.literal_sites(sink.literals, pattern=sink.kind == 'regex'):
                if literal in self.protocol_literals and self.owner[literal] is self.owner[sink.site]:
                    continue
                uses[literal].add((sink.site, sink.kind, role))
        shared = self.forward({literal: 1 for literal, sites in uses.items()
                               if any(role == 'segnalato' for _, _, role in sites)})
        for site, values in self.escapes.items():
            source = any(self.possibly_human(value) for value in values)
            for value in values:
                for lane in (value, (value, 'keys'), (value, 'values')):
                    if not source and lane not in shared:
                        continue
                    for literal in self.literal_sites(lane):
                        if source or literal in shared:
                            uses[literal].add((site, 'passaggio non risolto', 'opaco'))
        for site, value in self.technical_access.items():
            if value in shared:
                for literal in self.literal_sites(value):
                    if literal in shared:
                        uses[literal].add((site, 'accesso a una proprietà', 'opaco'))
        technical = {literal for sink in self.sinks
                     if sink.text not in self.possible and sink.literals in shared
                     for literal in self.literal_sites(sink.literals, pattern=sink.kind == 'regex')
                     if literal in shared}

        for literal, sites in uses.items():
            roles = {role for _, _, role in sites}
            mixed = 'segnalato' in roles and ('opaco' in roles or literal in technical)
            for site, kind, role in sites:
                yield self.finding(literal, site, kind, 'misto' if mixed else role)

    def possibly_human(self, value):
        return any(node in self.possible for node in (value, (value, 'keys'), (value, 'values')))

    def finding(self, literal, site, kind, role):
        owner, consumer = self.owner[literal], self.owner[site]
        if site not in self.signatures:
            self.signatures[site] = hashlib.sha256(ast.dump(site).encode()).hexdigest()
        return Finding(
            owner.path, literal.lineno, literal.col_offset, owner.qualname(literal),
            consumer.path, site.lineno, consumer.qualname(site), self.signatures[site], kind, role,
            literal.value,
        )


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    column: int
    owner: str
    consumer: str
    consumer_line: int
    scope: str
    expression: str
    kind: str
    role: str
    literal: str

    @property
    def identity(self):
        return (self.role, self.path, self.owner, self.consumer, self.scope,
                self.expression, self.kind, self.literal)


def read_sources(runtime: Path):
    scanner = Path(__file__).name
    return {path.relative_to(runtime).as_posix(): path.read_text(encoding='utf-8')
            for path in sorted(runtime.rglob('*.py')) if path.name != scanner
            and not any(part.startswith('.') for part in path.relative_to(runtime).parts)}

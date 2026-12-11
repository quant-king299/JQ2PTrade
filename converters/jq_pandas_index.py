"""Conservative positional indexing repair for direct attribute_history frames."""
import ast


def repair_history_positions(source):
    tree = ast.parse(source)
    lines = source.encode('utf-8').splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    edits = []
    for scope in ast.walk(tree):
        if not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        # Only direct, unconditional assignments; skip reassignment and aliases.
        for assignment in scope.body:
            if not isinstance(assignment, ast.Assign) or len(assignment.targets) != 1:
                continue
            target, call = assignment.targets[0], assignment.value
            if not isinstance(target, ast.Name) or not isinstance(call, ast.Call):
                continue
            if not isinstance(call.func, ast.Name) or call.func.id != 'attribute_history':
                continue
            name = target.id
            stores = [n for n in ast.walk(scope) if isinstance(n, ast.Name)
                      and n.id == name and isinstance(n.ctx, ast.Store)]
            if len(stores) != 1:
                continue
            df = next((k.value for k in call.keywords if k.arg == 'df'), None)
            if len(call.args) > 6:
                df = call.args[6]
            if df is not None and not (isinstance(df, ast.Constant) and df.value is True):
                continue
            if any(k.arg is None for k in call.keywords):
                continue
            fields = call.args[3] if len(call.args) > 3 else next(
                (k.value for k in call.keywords if k.arg == 'fields'), None)
            try:
                fields = ast.literal_eval(fields)
            except (ValueError, TypeError):
                continue
            fields = [fields] if isinstance(fields, str) else fields
            if not isinstance(fields, (tuple, list)) or not all(isinstance(f, str) for f in fields):
                continue
            for statement in scope.body:
                if statement.lineno <= assignment.end_lineno:
                    continue
                for node in ast.walk(statement):
                    if not isinstance(node, ast.Subscript) or not isinstance(node.ctx, ast.Load):
                        continue
                    column = node.value
                    if not isinstance(column, ast.Subscript) or not isinstance(column.value, ast.Name) or column.value.id != name:
                        continue
                    if not isinstance(column.slice, ast.Constant) or column.slice.value not in fields:
                        continue
                    # Negative literal indexing expresses the legacy last-row idiom.
                    idx = node.slice
                    if not (isinstance(idx, ast.UnaryOp) and isinstance(idx.op, ast.USub)
                            and isinstance(idx.operand, ast.Constant)
                            and type(idx.operand.value) is int and idx.operand.value > 0):
                        continue
                    pos = offsets[column.end_lineno - 1] + column.end_col_offset
                    edits.append(pos)
    raw = source.encode('utf-8')
    for pos in sorted(set(edits), reverse=True):
        raw = raw[:pos] + b'.iloc' + raw[pos:]
    return raw.decode('utf-8'), len(set(edits))

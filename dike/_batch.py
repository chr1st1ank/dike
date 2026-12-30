"""Implementation of the @dike.batch decorator."""

import asyncio
import functools
import inspect
from collections import OrderedDict
from collections.abc import Iterable as IterableABC
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Coroutine, Dict, Iterable, List, Optional, Tuple, Union

try:
    import numpy as np  # type: ignore
except ImportError:
    np = None


def _normalize_group_by(group_by: Optional[Union[str, Iterable[str]]]) -> Tuple[str, ...]:
    """Normalize and validate the `group_by` parameter into a deduplicated tuple of names."""
    if group_by is None:
        return ()
    if isinstance(group_by, str):
        return (group_by,)
    if isinstance(group_by, IterableABC):
        group_by_list: List[str] = []
        for item in group_by:
            if not isinstance(item, str):
                raise ValueError(
                    f"group_by must contain parameter names as strings, but got {item!r}"
                )
            if item not in group_by_list:
                group_by_list.append(item)
        return tuple(group_by_list)
    raise ValueError(
        f"group_by must be a parameter name or iterable of parameter names, got {group_by!r}"
    )


def _make_hashable(value: Any) -> Any:
    """Convert common unhashable containers into hashable equivalents for grouping."""
    try:
        hash(value)
    except TypeError:
        if isinstance(value, list):
            return (list, tuple(_make_hashable(item) for item in value))
        if isinstance(value, tuple):
            return (tuple, tuple(_make_hashable(item) for item in value))
        if isinstance(value, dict):
            return (dict, frozenset((k, _make_hashable(v)) for k, v in value.items()))
        if isinstance(value, set):
            return (set, frozenset(_make_hashable(item) for item in value))
        raise
    return value


def _concat_values(values: Iterable[Any], argument_type: str) -> Any:
    """Concatenate a sequence of list or numpy array batch items."""
    if argument_type == "list":
        return [element for value in values for element in value]
    return np.concatenate(list(values))


@dataclass(frozen=True)
class _GroupedSignature:
    """Parsed parameter layout for a `@batch` function using `group_by`."""

    sig: inspect.Signature
    group_by_args: Tuple[str, ...]
    batchable_param_names: List[str]
    var_pos_name: Optional[str]
    var_kw_name: Optional[str]


def _validate_group_by_signature(
    sig: inspect.Signature, group_by_args: Tuple[str, ...], func_name: str
) -> _GroupedSignature:
    """Validate `group_by` names against `sig` and return batchable parameter descriptors."""
    for name in group_by_args:
        if name not in sig.parameters:
            raise ValueError(f'Unknown group_by argument "{name}" for function {func_name}')
        if sig.parameters[name].kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            raise ValueError(f'Cannot group by variadic argument "{name}" in function {func_name}')

    batchable_param_names: List[str] = []
    var_pos_name: Optional[str] = None
    var_kw_name: Optional[str] = None
    for name, param in sig.parameters.items():
        if name in group_by_args:
            continue
        if param.kind == inspect.Parameter.VAR_POSITIONAL:
            var_pos_name = name
        elif param.kind == inspect.Parameter.VAR_KEYWORD:
            var_kw_name = name
        else:
            batchable_param_names.append(name)

    if not batchable_param_names and var_pos_name is None and var_kw_name is None:
        raise ValueError(f"Function {func_name} must have at least one batchable argument")
    return _GroupedSignature(sig, group_by_args, batchable_param_names, var_pos_name, var_kw_name)


def _prepare_ungrouped_call(
    args: Tuple[Any, ...], kwargs: Dict[str, Any], queue: Optional[List[Any]]
) -> Tuple[Any, int, Tuple[Tuple[Any, ...], Dict[str, Any]]]:
    """Validate and prepare call arguments when `group_by` is not configured."""
    if queue and (len(args) != len(queue[0][0]) or kwargs.keys() != queue[0][1].keys()):
        raise ValueError("Inconsistent use of positional and keyword arguments")
    n_rows_call = 0
    if args:
        n_rows_call = len(args[0])
    elif kwargs:
        for v in kwargs.values():
            n_rows_call = len(v)
            break  # We only need one arbitrary keyword argument
    if n_rows_call == 0:
        raise ValueError("Function called with empty collections as arguments")
    return None, n_rows_call, (args, kwargs)


def _count_grouped_rows(
    batchable_named: Dict[str, Any], var_pos: Tuple[Any, ...], var_kw: Dict[str, Any]
) -> int:
    """Count rows in the first batchable argument of a grouped call."""
    if batchable_named:
        return len(next(iter(batchable_named.values())))
    if var_pos:
        return len(var_pos[0])
    if var_kw:
        return len(next(iter(var_kw.values())))
    return 0


def _prepare_grouped_call(
    args: Tuple[Any, ...],
    kwargs: Dict[str, Any],
    group_spec: _GroupedSignature,
    call_args_queue: Dict[Any, List[Any]],
) -> Tuple[
    Tuple[Any, ...],
    int,
    Tuple[Dict[str, Any], Tuple[Any, ...], Dict[str, Any], Dict[str, Any]],
]:
    """Bind, validate, and group call arguments when `group_by` is configured."""
    bound = group_spec.sig.bind(*args, **kwargs)
    bound.apply_defaults()
    group_key = tuple(_make_hashable(bound.arguments[name]) for name in group_spec.group_by_args)
    group_values = {name: bound.arguments[name] for name in group_spec.group_by_args}
    batchable_named = {name: bound.arguments[name] for name in group_spec.batchable_param_names}
    var_pos = bound.arguments[group_spec.var_pos_name] if group_spec.var_pos_name else ()
    var_kw = bound.arguments[group_spec.var_kw_name] if group_spec.var_kw_name else {}

    queue = call_args_queue.get(group_key)
    if queue and (
        (group_spec.var_pos_name and len(var_pos) != len(queue[0][1]))
        or (group_spec.var_kw_name and var_kw.keys() != queue[0][2].keys())
    ):
        raise ValueError("Inconsistent use of positional and keyword arguments")

    n_rows_call = _count_grouped_rows(batchable_named, var_pos, var_kw)
    if n_rows_call == 0:
        raise ValueError("Function called with empty collections as arguments")
    return group_key, n_rows_call, (batchable_named, var_pos, var_kw, group_values)


# Deactivate mccabe's complexity warnings which doesn't like closures
def batch(  # noqa: PLR0915, C901
    *,
    target_batch_size: int,
    max_waiting_time: float,
    max_processing_time: float = 10.0,
    argument_type: str = "list",
    group_by: Optional[Union[str, Iterable[str]]] = None,
) -> Callable[[Callable[..., Coroutine[Any, Any, Any]]], Callable[..., Coroutine[Any, Any, Any]]]:
    """@batch is a decorator to cumulate function calls and process them in batches.

    Not thread-safe.

    The function to wrap must have arguments of type list or `numpy.array` which can be aggregated.
    It must return just a single value of the same type. The type has to be specified with the
    `argument_type` parameter of the decorator.

    Args:
        target_batch_size: As soon as the collected function arguments reach target_batch_size,
            the wrapped function is called and the results are returned. Note that the function
            may also be called with longer arguments than target_batch_size.
        max_waiting_time: Maximum waiting time in seconds before calling the underlying function
            although the target_batch_size hasn't been reached.
        max_processing_time: Maximum time in seconds for the processing itself (without waiting)
            before an asyncio.TimeoutError is raised. Note: It is strongly advised to set a
            reasonably strict timeout here in order not to create starving tasks which never finish
            in case something is wrong with the backend call.
        argument_type: The type of function argument used for batching. One of "list" or "numpy".
            Per default "list" is used, i.e. it is assumed that the input arguments to the
            wrapped functions are lists which can be concatenated. If set to "numpy" the arguments
            are assumed to be numpy arrays which can be concatenated by numpy.concatenate()
            along axis 0.
        group_by: Optional parameter name or iterable of parameter names whose values are not
            batched, but instead used to group calls together. Calls with equal values for these
            arguments are batched together and the non-batchable arguments are passed as-is.

    Raises:
        ValueError: If the arguments target_batch_size or max_waiting time are not >= 0, if the
            argument_type is invalid, or if group_by is invalid or references unknown/variadic
            parameters.
        ValueError: When calling the function with incorrect or inconsistent arguments.
        asyncio.TimeoutError: Is raised when calling the wrapped function takes longer than
            max_processing_time

    Returns:
        A coroutine function which executed the wrapped function with batches of input arguments.

    The wrapped function is called with concatenated arguments of multiple calls.

    Notes:
    - The decorator is not thread-safe, but only allows for concurrent access by async functions.
        The wrapped function may use multithreading, but only one thread at a time may call the
        function in order to avoid race conditions.
    - The return value of the wrapped function must be a single iterable.
    - Unless `group_by` is used, all calls to the underlying function need to have the same number
        of positional arguments and the same keyword arguments. It also isn't possible to mix the
        two ways to pass an argument. The same argument always has to be passed either as keyword
        argument or as positional argument.

    Example:
        >>> import asyncio
        >>> import dike
        ...
        ...
        >>> @dike.batch(target_batch_size=3, max_waiting_time=10)
        ... async def f(arg1, arg2):
        ...     print(f"arg1: {arg1}")
        ...     print(f"arg2: {arg2}")
        ...     return [10, 11, 12]
        ...
        ...
        >>> async def main():
        ...     result = await asyncio.gather(
        ...         f([0], ["a"]),
        ...         f([1], ["b"]),
        ...         f([2], ["c"]),
        ...     )
        ...
        ...     print(f"Result: {result}")
        ...
        ...
        >>> asyncio.run(main())
        arg1: [0, 1, 2]
        arg2: ['a', 'b', 'c']
        Result: [[10], [11], [12]]
    """
    if not target_batch_size > 0:
        raise ValueError(f"target_batch_size must be > 0, but got {target_batch_size}")
    if not max_waiting_time > 0:
        raise ValueError(f"max_waiting_time must be > 0, but got {max_waiting_time}")
    if argument_type not in {"list", "numpy"}:
        raise ValueError(
            f'Invalid argument_type "{argument_type}". Must be one of "string", "numpy"'
        )
    if argument_type == "numpy" and np is None:
        raise ValueError('Unable to use "numpy" as argument_type because numpy is not available')
    group_by_args = _normalize_group_by(group_by)

    def decorator(func):  # noqa: C901, PLR0915
        group_spec = (
            _validate_group_by_signature(inspect.signature(func), group_by_args, func.__name__)
            if group_by_args
            else None
        )

        next_batch_id: int = 0
        active_batches: Dict[Any, int] = {}
        call_args_queue: Dict[Any, List[Any]] = {}
        n_rows_in_queue: Dict[Any, int] = {}
        result_ready_events: Dict[int, asyncio.Event] = {}
        results: Dict[int, Union[Exception, List]] = {}
        num_results_ready: Dict[int, int] = {}

        @functools.wraps(func)
        async def batching_call(*args, **kwargs):
            """This is the actual wrapper function which controls the process."""
            nonlocal \
                results, \
                num_results_ready, \
                result_ready_events, \
                call_args_queue, \
                n_rows_in_queue

            with enqueue(args, kwargs) as (group_key, my_batch_no, start_index, stop_index):
                await wait_for_calculation(group_key, my_batch_no)
                return get_results(start_index, stop_index, my_batch_no)

        @contextmanager
        def enqueue(args, kwargs):
            """Add call arguments to queue and get the batch number and result indices."""
            nonlocal next_batch_id

            group_key, n_rows_call, entry = prepare_call(args, kwargs)
            if group_key not in active_batches:
                batch_no = next_batch_id
                next_batch_id += 1
                active_batches[group_key] = batch_no
                result_ready_events[batch_no] = asyncio.Event()
            else:
                batch_no = active_batches[group_key]
            start_index, stop_index = add_args_to_queue(group_key, n_rows_call, entry)
            try:
                yield group_key, batch_no, start_index, stop_index
            finally:
                remove_result(batch_no)

        def prepare_call(args, kwargs):
            """Validate call arguments, resolve group key, and count rows."""
            if group_spec is None:
                return _prepare_ungrouped_call(args, kwargs, call_args_queue.get(None))
            return _prepare_grouped_call(args, kwargs, group_spec, call_args_queue)

        def add_args_to_queue(group_key, n_rows_call, entry):
            """Add a new argument vector to the queue and return result indices."""
            call_args_queue.setdefault(group_key, []).append(entry)
            offset = n_rows_in_queue.get(group_key, 0)
            n_rows_in_queue[group_key] = offset + n_rows_call
            return offset, n_rows_in_queue[group_key]

        async def wait_for_calculation(group_key, batch_no_to_calculate):
            """Pause until the result becomes available or trigger the calculation on timeout."""
            if n_rows_in_queue.get(group_key, 0) >= target_batch_size:
                await calculate(group_key, batch_no_to_calculate)
            else:
                try:
                    await asyncio.wait_for(
                        result_ready_events[batch_no_to_calculate].wait(), timeout=max_waiting_time
                    )
                except asyncio.TimeoutError:
                    if active_batches.get(group_key) == batch_no_to_calculate:
                        await calculate(group_key, batch_no_to_calculate)
                    else:
                        await asyncio.wait_for(
                            result_ready_events[batch_no_to_calculate].wait(),
                            timeout=max_processing_time,
                        )

        async def calculate(group_key, batch_no_to_calculate):
            """Call the decorated coroutine with batched arguments."""
            if active_batches.get(group_key) == batch_no_to_calculate:
                n_results = len(call_args_queue[group_key])
                args, kwargs = pop_args_from_queue(group_key)
                try:
                    results[batch_no_to_calculate] = await func(*args, **kwargs)
                except Exception as e:  # pylint: disable=broad-except  # noqa: BLE001
                    results[batch_no_to_calculate] = e
                num_results_ready[batch_no_to_calculate] = n_results
                result_ready_events[batch_no_to_calculate].set()

        def pop_args_from_queue(group_key):
            """Get all collected arguments for a group from the queue as a batch."""
            queue = call_args_queue.pop(group_key)
            n_rows_in_queue.pop(group_key)
            active_batches.pop(group_key)

            if group_spec is None:
                n_args = len(queue[0][0])
                args = [
                    _concat_values((call_args[j] for call_args, _ in queue), argument_type)
                    for j in range(n_args)
                ]
                kwargs = {
                    k: _concat_values((call_kwargs[k] for _, call_kwargs in queue), argument_type)
                    for k in queue[0][1]
                }
                return args, kwargs

            _, first_var_pos, first_var_kw, first_group_values = queue[0]
            batched_arguments: "OrderedDict[str, Any]" = OrderedDict()
            for name in group_spec.sig.parameters:
                if name in first_group_values:
                    batched_arguments[name] = first_group_values[name]
                elif name == group_spec.var_pos_name:
                    batched_arguments[name] = tuple(
                        _concat_values((entry[1][j] for entry in queue), argument_type)
                        for j in range(len(first_var_pos))
                    )
                elif name == group_spec.var_kw_name:
                    batched_arguments[name] = {
                        k: _concat_values((entry[2][k] for entry in queue), argument_type)
                        for k in first_var_kw
                    }
                else:
                    batched_arguments[name] = _concat_values(
                        (entry[0][name] for entry in queue), argument_type
                    )

            bound = inspect.BoundArguments(group_spec.sig, batched_arguments)
            return bound.args, bound.kwargs

        def get_results(start_index: int, stop_index: int, batch_no):
            """Pop the results for a certain index range from the output buffer."""
            if isinstance(results[batch_no], Exception):
                exc = results[batch_no]
                raise exc  # type: ignore
            results_to_return = results[batch_no][start_index:stop_index]  # type: ignore
            return results_to_return

        def remove_result(batch_no):
            """Reduce reference count to output buffer and eventually delete it."""
            if num_results_ready[batch_no] == 1:
                del result_ready_events[batch_no]
                del results[batch_no]
                del num_results_ready[batch_no]
            else:
                num_results_ready[batch_no] -= 1

        return batching_call

    return decorator

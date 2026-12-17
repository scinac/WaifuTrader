import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState, type FormEvent } from "react";
import { api, type Order, type OrderChanges } from "../lib/api";

type Field = keyof OrderChanges;

const LABEL: Record<Field, string> = {
  qty: "Quantity",
  limit_price: "Limit price (EUR)",
  stop_price: "Stop price (EUR)",
  take_profit: "Target price (EUR)",
  trail_amount: "Trail (EUR)",
  trail_pct: "Trail (%)",
};

const isPositive = (value: string) => /^\d*\.?\d+$/.test(value) && Number(value) > 0;

function editableFields(order: Order): Field[] {
  switch (order.type) {
    case "limit": return ["qty", "limit_price"];
    case "stop": return ["qty", "stop_price"];
    // Once the stop has fired, only the limit part is still live.
    case "stop_limit": return order.triggered ? ["qty", "limit_price"] : ["qty", "stop_price", "limit_price"];
    case "take_profit": return ["qty", "take_profit"];
    case "trailing_stop": return ["qty", order.trail_pct ? "trail_pct" : "trail_amount"];
    default: return ["qty"];
  }
}

/** Mounted while an order is being edited; unmount it from onClose. */
export function EditOrder({ order, onClose }: { order: Order; onClose: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const client = useQueryClient();
  // The order as it was when the dialog opened, so a live update can't change what is being edited.
  const [original] = useState(order);
  const fields = editableFields(original);
  const [values, setValues] = useState<OrderChanges>(() =>
    Object.fromEntries(fields.map((f) => [f, original[f] ?? ""])));

  useEffect(() => {
    dialog.current?.showModal();
  }, []);

  const save = useMutation({
    mutationFn: (changes: OrderChanges) => api.modifyOrder(original.id, changes),
    onSuccess: () => dialog.current?.close(),
    onSettled: () => {
      for (const name of ["account", "positions", "orders", "fills", "preview"]) {
        void client.invalidateQueries({ queryKey: [name] });
      }
    },
  });

  const changes: OrderChanges = Object.fromEntries(
    fields.filter((f) => values[f] !== original[f]).map((f) => [f, values[f]]));
  const valid = fields.every((f) => isPositive(values[f] ?? ""));
  const changed = Object.keys(changes).length > 0;

  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (valid && changed) save.mutate(changes);
  };

  const name = `${original.side === "buy" ? "buy" : "sell"} ${original.instrument_id.split(":").at(-1)}`;
  return (
    <dialog ref={dialog} className="confirm" aria-label={`Edit order: ${name}`} onClose={onClose}>
      <form onSubmit={submit}>
        <h2>Edit order: {name}</h2>
        {original.triggered && <p>The stop has already triggered, so its stop price can't change anymore.</p>}
        {fields.map((field, i) => (
          <label key={field}>
            {LABEL[field]}
            <input
              inputMode="decimal"
              autoComplete="off"
              autoFocus={i === 1}
              value={values[field] ?? ""}
              onChange={(e) => setValues({ ...values, [field]: e.target.value.trim() })}
            />
          </label>
        ))}
        {save.error && <p className="form-error" role="alert">{save.error.message}</p>}
        <div className="confirm-actions">
          <button type="button" className="button" onClick={() => dialog.current?.close()}>Keep as is</button>
          <button className="button primary" disabled={!valid || !changed || save.isPending}>
            {save.isPending ? "Saving…" : "Save changes"}
          </button>
        </div>
      </form>
    </dialog>
  );
}

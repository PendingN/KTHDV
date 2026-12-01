"use client";
import { useState } from "react";
import { PlusIcon, WalletIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { api } from "@/lib/api";
import type { Wallet, Category } from "@/lib/contracts";
import { formatMoney } from "@/lib/money";
import { CardsSkeleton, TableSkeleton } from "./loading";
import {
  Page,
  Panel,
  ResourceState,
  DataTable,
  Editor,
  Action,
  useResource,
} from "./common";
export function Accounts() {
  const wallets = useResource<Wallet[]>("ledger", "/wallets"),
    categories = useResource<Category[]>("ledger", "/categories");
  // Ví và danh mục đã xoá vẫn được trả về để giao dịch cũ hiển thị đúng tên, nhưng ẩn khỏi danh sách quản lý.
  const visibleWallets = wallets.data?.filter((w) => w.active);
  const visibleCategories = categories.data?.filter((c) => c.active);
  const [edit, setEdit] = useState<{
    type: "wallets" | "categories";
    item?: Wallet | Category;
  } | null>(null);
  function reload() {
    wallets.reload();
    categories.reload();
  }
  return (
    <Page
      title="Ví & danh mục"
      actions={
        <>
          <Button onClick={() => setEdit({ type: "wallets" })}>
            <PlusIcon />
            Thêm ví
          </Button>
          <Button
            variant="outline"
            onClick={() => setEdit({ type: "categories" })}
          >
            Thêm danh mục
          </Button>
        </>
      }
    >
      <Panel title="Ví tiền">
        <ResourceState
          resource={wallets}
          empty={visibleWallets?.length === 0}
          fallback={<CardsSkeleton />}
        />
        <div className="grid gap-4 md:grid-cols-2 xl:grid-cols-3">
          {visibleWallets?.map((w) => (
            <div
              key={w.id}
              className="motion-item space-y-4 rounded-xl border bg-muted/20 p-5"
            >
              <div className="flex items-center justify-between">
                <WalletIcon className="size-5 text-muted-foreground" />
              </div>
              <div>
                <h2 className="font-medium">{w.name}</h2>
                <p className="mt-2 break-words text-2xl font-semibold tracking-tight">
                  {formatMoney(w.balance_minor, w.currency)}
                </p>
              </div>
              <div className="flex gap-2">
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() => setEdit({ type: "wallets", item: w })}
                >
                  Sửa
                </Button>
                <Action
                  confirm={
                    Number(w.balance_minor) === 0
                      ? `Xoá ví "${w.name}"? Các giao dịch cũ vẫn được giữ.`
                      : undefined
                  }
                  run={async () => {
                    if (Number(w.balance_minor) !== 0)
                      throw new Error(
                        "Ví còn số dư. Hãy chuyển hết tiền sang ví khác trước khi xoá.",
                      );
                    await api("ledger", "/wallets/" + w.id, {
                      method: "PATCH",
                      body: { name: w.name, active: false },
                    });
                  }}
                  onDone={reload}
                >
                  Xoá
                </Action>
              </div>
            </div>
          ))}
        </div>
      </Panel>
      <Panel title="Danh mục thu chi">
        <ResourceState
          resource={categories}
          fallback={<TableSkeleton />}
          empty={visibleCategories?.length === 0}
        />
        {!!visibleCategories?.length && (
          <DataTable
            columns={["Tên danh mục", "Loại", "Thao tác"]}
            rows={visibleCategories.map((c) => ({
              id: c.id,
              cells: [
                c.name,
                c.kind === "income" ? "Thu nhập" : "Chi tiêu",
                <div key="actions" className="flex gap-2">
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => setEdit({ type: "categories", item: c })}
                  >
                    Sửa
                  </Button>
                  <Action
                    confirm={`Xoá danh mục "${c.name}"? Các giao dịch cũ vẫn được giữ.`}
                    run={() =>
                      api("ledger", "/categories/" + c.id, {
                        method: "PATCH",
                        body: { name: c.name, active: false },
                      })
                    }
                    onDone={reload}
                  >
                    Xoá
                  </Action>
                </div>,
              ],
            }))}
          />
        )}
      </Panel>
      {edit && (
        <Editor
          title={
            (edit.item ? "Sửa " : "Thêm ") +
            (edit.type === "wallets" ? "ví" : "danh mục")
          }
          initial={{
            name: edit.item?.name || "",
            currency: "VND",
            kind: "expense",
          }}
          fields={[
            { name: "name", label: "Tên" },
            ...(!edit.item
              ? edit.type === "wallets"
                ? []
                : [
                    {
                      name: "kind",
                      label: "Loại danh mục",
                      options: [
                        { value: "income", label: "Thu nhập" },
                        { value: "expense", label: "Chi tiêu" },
                      ],
                    },
                  ]
              : []),
          ]}
          onClose={() => setEdit(null)}
          onSave={async (v) => {
            await api(
              "ledger",
              "/" + edit.type + (edit.item ? "/" + edit.item.id : ""),
              {
                method: edit.item ? "PATCH" : "POST",
                body: edit.item
                  ? { name: v.name, active: !!edit.item.active }
                  : edit.type === "wallets"
                    ? { name: v.name, currency: "VND" }
                    : { name: v.name, kind: v.kind },
              },
            );
            reload();
          }}
        />
      )}
    </Page>
  );
}

import { useEffect, useState } from "react";
import { getStoredToken, setStoredToken } from "@/lib/api";
import { Button, Input, Modal } from "@/components/ui/primitives";

interface AdminTokenModalProps {
  open: boolean;
  title?: string;
  onClose: () => void;
  onSaved?: () => void;
}

export function AdminTokenModal({
  open,
  title = "访问令牌配置",
  onClose,
  onSaved,
}: AdminTokenModalProps) {
  const [tokenInput, setTokenInput] = useState(() => getStoredToken());

  useEffect(() => {
    if (open) {
      setTokenInput(getStoredToken());
    }
  }, [open]);

  const handleSave = () => {
    setStoredToken(tokenInput);
    onClose();
    onSaved?.();
  };

  return (
    <Modal open={open} title={title} onClose={onClose} maxWidth="max-w-md">
      <div className="space-y-4">
        <p className="text-xs text-slate-600">
          请输入后端配置的 <code className="rounded bg-slate-100 px-1">DATAPILOT_ADMIN_TOKEN</code>
          。令牌仅保存在当前浏览器会话（sessionStorage）中，关闭标签页自动清除。
        </p>
        <Input
          type="password"
          value={tokenInput}
          onChange={(e) => setTokenInput(e.target.value)}
          placeholder="输入 Bearer Token"
        />
        <div className="flex justify-end gap-2">
          <Button variant="outline" onClick={onClose}>
            取消
          </Button>
          <Button onClick={handleSave}>保存并解锁</Button>
        </div>
      </div>
    </Modal>
  );
}

import { Check, CheckCircle2, XCircle } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";

/**
 * The outcome of an admin action, centred over the page so it is seen without
 * scrolling back to the top. Green for success, red for failure.
 */
export function ResultDialog({
  error,
  message,
  onClose,
}: {
  error: string;
  message: string;
  onClose: () => void;
}) {
  const failed = Boolean(error);
  const open = failed || Boolean(message);
  const Icon = failed ? XCircle : CheckCircle2;
  return (
    <Dialog open={open} onOpenChange={(next) => !next && onClose()}>
      <DialogContent
        role={failed ? "alertdialog" : "dialog"}
        className={`max-w-md border-t-4 ${failed ? "border-t-conflict" : "border-t-verified"}`}
      >
        <DialogHeader>
          <DialogTitle
            className={`flex items-center gap-2 ${failed ? "text-conflict" : "text-verified"}`}
          >
            <Icon className="h-5 w-5 shrink-0" aria-hidden="true" />
            {failed ? "操作未完成" : "操作已完成"}
          </DialogTitle>
          <DialogDescription className="whitespace-pre-wrap break-words pt-2 text-left text-foreground">
            {failed ? error : message}
          </DialogDescription>
        </DialogHeader>
        <DialogFooter>
          <Button autoFocus variant={failed ? "destructive" : "default"} onClick={onClose}>
            <Check aria-hidden="true" />
            知道了
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

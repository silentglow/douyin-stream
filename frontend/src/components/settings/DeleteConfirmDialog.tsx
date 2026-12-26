import { X } from 'lucide-react';
import { AnimatePresence, motion } from 'framer-motion';

interface DeleteConfirmDialogProps {
  confirmDelete: { type: string; id: string; name: string } | null;
  onClose: () => void;
  onDelete: (type: string, id: string) => void;
}

export function DeleteConfirmDialog({ confirmDelete, onClose, onDelete }: DeleteConfirmDialogProps) {
  return (
    <AnimatePresence>
      {confirmDelete && (
        <motion.div
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          exit={{ opacity: 0 }}
          transition={{ duration: 0.2 }}
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 backdrop-blur-sm"
          onClick={onClose}
        >
          <motion.div
            initial={{ scale: 0.92, opacity: 0 }}
            animate={{ scale: 1, opacity: 1 }}
            exit={{ scale: 0.92, opacity: 0 }}
            transition={{ type: 'spring', stiffness: 400, damping: 30 }}
            className="bg-surface rounded-xl p-6 w-full max-w-sm mx-4 shadow-xl border border-border-subtle"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between mb-4">
              <h3 className="text-lg font-semibold text-fg-primary">删除确认</h3>
              <button onClick={onClose} className="p-1.5 rounded-lg hover:bg-black/[0.04] active:scale-[0.92] transition-colors">
                <X className="w-4 h-4 text-fg-muted" />
              </button>
            </div>
            <p className="text-sm text-fg-muted mb-6">
              确定要删除「{confirmDelete.name}」吗？此操作不可撤销。
            </p>
            <div className="flex gap-3">
              <button
                onClick={onClose}
                className="flex-1 py-2.5 rounded-lg bg-sunken text-sm font-medium hover:bg-black/[0.04] transition-colors text-fg-primary"
              >
                取消
              </button>
              <button
                onClick={() => onDelete(confirmDelete.type, confirmDelete.id)}
                className="flex-1 py-2.5 rounded-lg bg-err text-white text-sm font-medium hover:brightness-110 transition-all active:scale-[0.96]"
              >
                删除
              </button>
            </div>
          </motion.div>
        </motion.div>
      )}
    </AnimatePresence>
  );
}

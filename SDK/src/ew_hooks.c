/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#include <ew_hooks.h>

#include <dlfcn.h>
#include <mach-o/dyld.h>
#include <mach-o/loader.h>
#include <mach-o/nlist.h>
#include <mach/mach.h>
#include <mach/mach_vm.h>
#include <mach/vm_map.h>
#include <objc/runtime.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#if defined(__has_feature)
#if __has_feature(ptrauth_calls)
#include <ptrauth.h>
#define EW_HAS_PTRAUTH 1
#endif
#endif
#ifndef EW_HAS_PTRAUTH
#define EW_HAS_PTRAUTH 0
#endif

typedef struct ew_rebound_slot {
    void **slot_addr;
    uintptr_t orig_raw;
    uintptr_t patched_raw;
    bool is_auth_slot;
} ew_rebound_slot_t;

typedef struct ew_hook_entry {
    ew_hook_handle_t handle;
    ew_hook_kind_t kind;
    bool active;
    /* ObjC swizzle state */
    Class objc_cls;
    SEL objc_sel;
    IMP objc_orig_imp;
    IMP objc_replacement_imp;
    /* C symbol rebind state */
    ew_rebound_slot_t *slots;
    size_t slot_count;
    size_t slot_cap;
} ew_hook_entry_t;

static uintptr_t page_align_down(uintptr_t addr, size_t page_sz) {
    return addr & ~(uintptr_t)(page_sz - 1);
}

static int query_page_protection(uintptr_t page_addr, vm_prot_t *out_prot) {
    mach_vm_address_t addr = (mach_vm_address_t)page_addr;
    mach_vm_size_t size = 0;
    vm_region_basic_info_data_64_t info;
    mach_msg_type_number_t count = VM_REGION_BASIC_INFO_COUNT_64;
    mach_port_t obj = MACH_PORT_NULL;
    kern_return_t kr = mach_vm_region(
        mach_task_self(),
        &addr,
        &size,
        VM_REGION_BASIC_INFO_64,
        (vm_region_info_t)&info,
        &count,
        &obj
    );
    if (obj != MACH_PORT_NULL) {
        mach_port_deallocate(mach_task_self(), obj);
    }
    if (kr != KERN_SUCCESS) return EW_ERR_RUNTIME;
    if (out_prot) *out_prot = info.protection;
    return EW_OK;
}

static int write_slot_raw(void **slot_addr, uintptr_t raw_val) {
    long page_l = sysconf(_SC_PAGESIZE);
    size_t page_sz = (page_l > 0) ? (size_t)page_l : 16384u;
    uintptr_t page = page_align_down((uintptr_t)slot_addr, page_sz);
    vm_prot_t orig_prot = VM_PROT_READ | VM_PROT_WRITE;
    bool have_orig = (query_page_protection(page, &orig_prot) == EW_OK);
    bool need_protect = (!have_orig || ((orig_prot & VM_PROT_WRITE) == 0));

    if (need_protect) {
        kern_return_t kr = vm_protect(
            mach_task_self(), (vm_address_t)page, (vm_size_t)page_sz,
            FALSE, VM_PROT_READ | VM_PROT_WRITE
        );
        if (kr != KERN_SUCCESS) {
            kr = vm_protect(
                mach_task_self(), (vm_address_t)page, (vm_size_t)page_sz,
                FALSE, VM_PROT_READ | VM_PROT_WRITE | VM_PROT_COPY
            );
        }
        if (kr != KERN_SUCCESS) {
            return EW_ERR_RUNTIME;
        }
    }

    uintptr_t *dst = (uintptr_t *)slot_addr;
    __atomic_store_n(dst, raw_val, __ATOMIC_RELEASE);

    if (need_protect && have_orig) {
        (void)vm_protect(
            mach_task_self(), (vm_address_t)page, (vm_size_t)page_sz,
            FALSE, orig_prot
        );
    }
    return EW_OK;
}

static void *read_slot_as_c_fn(void **slot_addr, bool is_auth_slot) {
    uintptr_t raw = __atomic_load_n((uintptr_t *)slot_addr, __ATOMIC_ACQUIRE);
    void *ptr = (void *)raw;
    if (!ptr) return NULL;
#if EW_HAS_PTRAUTH
    if (is_auth_slot) {
        return ptrauth_auth_and_resign(
            ptr,
            ptrauth_key_function_pointer, slot_addr,
            ptrauth_key_function_pointer, 0
        );
    }
    /* Non-auth GOT slots on arm64e may store unsigned pointers; sign for C indirect calls if needed. */
    void *stripped = ptrauth_strip(ptr, ptrauth_key_function_pointer);
    if (stripped == ptr) {
        return ptrauth_sign_unauthenticated(stripped, ptrauth_key_function_pointer, 0);
    }
    return ptr;
#else
    (void)is_auth_slot;
    return ptr;
#endif
}

static uintptr_t encode_c_fn_for_slot(void **slot_addr, void *replacement_fn, bool is_auth_slot) {
#if EW_HAS_PTRAUTH
    if (is_auth_slot) {
        void *resigned = ptrauth_auth_and_resign(
            replacement_fn,
            ptrauth_key_function_pointer, 0,
            ptrauth_key_function_pointer, slot_addr
        );
        return (uintptr_t)resigned;
    }
    return (uintptr_t)ptrauth_strip(replacement_fn, ptrauth_key_function_pointer);
#else
    (void)slot_addr;
    (void)is_auth_slot;
    return (uintptr_t)replacement_fn;
#endif
}

static int registry_reserve_locked(ew_hook_registry_t *reg) {
    if (reg->count < reg->capacity) return EW_OK;
    size_t new_cap = reg->capacity ? (reg->capacity * 2) : 16;
    ew_hook_entry_t *grown = (ew_hook_entry_t *)realloc(reg->entries, new_cap * sizeof(ew_hook_entry_t));
    if (!grown) return EW_ERR_RUNTIME;
    reg->entries = grown;
    reg->capacity = new_cap;
    return EW_OK;
}

static int entry_append_slot(ew_hook_entry_t *entry, void **slot_addr, uintptr_t orig_raw, uintptr_t patched_raw, bool is_auth_slot) {
    if (entry->slot_count == entry->slot_cap) {
        size_t new_cap = entry->slot_cap ? (entry->slot_cap * 2) : 8;
        ew_rebound_slot_t *grown = (ew_rebound_slot_t *)realloc(entry->slots, new_cap * sizeof(ew_rebound_slot_t));
        if (!grown) return EW_ERR_RUNTIME;
        entry->slots = grown;
        entry->slot_cap = new_cap;
    }
    ew_rebound_slot_t *s = &entry->slots[entry->slot_count++];
    s->slot_addr = slot_addr;
    s->orig_raw = orig_raw;
    s->patched_raw = patched_raw;
    s->is_auth_slot = is_auth_slot;
    return EW_OK;
}

static int revert_entry_locked(ew_hook_registry_t *reg, size_t idx) {
    ew_hook_entry_t *e = &reg->entries[idx];
    if (!e->active) return EW_OK;

    int rc = EW_OK;
    if (e->kind == EW_HOOK_KIND_OBJC) {
        Method m = class_getInstanceMethod(e->objc_cls, e->objc_sel);
        if (m) {
            IMP current = method_getImplementation(m);
            if (current == e->objc_replacement_imp) {
                method_setImplementation(m, e->objc_orig_imp);
            } else {
                /* Another active hook was stacked on top; bypass this entry in the chain. */
                for (size_t j = idx + 1; j < reg->count; ++j) {
                    ew_hook_entry_t *upper = &reg->entries[j];
                    if (upper->active && upper->kind == EW_HOOK_KIND_OBJC &&
                        upper->objc_cls == e->objc_cls && upper->objc_sel == e->objc_sel &&
                        upper->objc_orig_imp == e->objc_replacement_imp) {
                        upper->objc_orig_imp = e->objc_orig_imp;
                        break;
                    }
                }
            }
        }
    } else if (e->kind == EW_HOOK_KIND_C_REBIND) {
        /* Revert slots in reverse order using exact saved raw bits. */
        for (size_t s = e->slot_count; s > 0; --s) {
            ew_rebound_slot_t *sl = &e->slots[s - 1];
            uintptr_t cur = __atomic_load_n((uintptr_t *)sl->slot_addr, __ATOMIC_ACQUIRE);
            if (cur == sl->patched_raw) {
                if (write_slot_raw(sl->slot_addr, sl->orig_raw) != EW_OK) {
                    rc = EW_ERR_RUNTIME;
                }
            } else {
                /* Stacked C rebind above this entry: update upper entry's orig_raw. */
                for (size_t j = idx + 1; j < reg->count; ++j) {
                    ew_hook_entry_t *upper = &reg->entries[j];
                    if (!upper->active || upper->kind != EW_HOOK_KIND_C_REBIND) continue;
                    for (size_t u = 0; u < upper->slot_count; ++u) {
                        if (upper->slots[u].slot_addr == sl->slot_addr &&
                            upper->slots[u].orig_raw == sl->patched_raw) {
                            upper->slots[u].orig_raw = sl->orig_raw;
                        }
                    }
                }
            }
        }
        free(e->slots);
        e->slots = NULL;
        e->slot_count = 0;
        e->slot_cap = 0;
    }

    e->active = false;
    return rc;
}

int ew_hook_registry_init(ew_hook_registry_t *reg) {
    if (!reg) return EW_ERR_INVALID_ARG;
    memset(reg, 0, sizeof(*reg));
    if (pthread_mutex_init(&reg->lock, NULL) != 0) return EW_ERR_RUNTIME;
    reg->next_handle = 1;
    reg->initialized = true;
    return EW_OK;
}

int ew_hook_registry_destroy(ew_hook_registry_t *reg) {
    if (!reg) return EW_ERR_INVALID_ARG;
    if (!reg->initialized) return EW_OK;
    (void)ew_hooks_revert_all(reg);
    pthread_mutex_lock(&reg->lock);
    free(reg->entries);
    reg->entries = NULL;
    reg->count = 0;
    reg->capacity = 0;
    reg->initialized = false;
    pthread_mutex_unlock(&reg->lock);
    pthread_mutex_destroy(&reg->lock);
    return EW_OK;
}

size_t ew_hook_registry_active_count(ew_hook_registry_t *reg) {
    if (!reg || !reg->initialized) return 0;
    pthread_mutex_lock(&reg->lock);
    size_t n = 0;
    for (size_t i = 0; i < reg->count; ++i) {
        if (reg->entries[i].active) n += 1;
    }
    pthread_mutex_unlock(&reg->lock);
    return n;
}

int ew_hook_objc_swizzle(
    ew_hook_registry_t *reg,
    const char *class_name,
    const char *sel_name,
    bool is_class_method,
    IMP replacement_imp,
    IMP *out_orig_imp,
    ew_hook_handle_t *out_handle
) {
    if (out_orig_imp) *out_orig_imp = NULL;
    if (out_handle) *out_handle = EW_HOOK_HANDLE_INVALID;
    if (!reg || !reg->initialized || !class_name || !class_name[0] ||
        !sel_name || !sel_name[0] || !replacement_imp) {
        return EW_ERR_INVALID_ARG;
    }

    Class cls = objc_getClass(class_name);
    if (!cls) return EW_ERR_NOT_FOUND;
    if (is_class_method) {
        cls = object_getClass((id)cls);
        if (!cls) return EW_ERR_NOT_FOUND;
    }
    SEL sel = sel_registerName(sel_name);
    Method method = class_getInstanceMethod(cls, sel);
    if (!method) return EW_ERR_NOT_FOUND;

    pthread_mutex_lock(&reg->lock);
    int rc = registry_reserve_locked(reg);
    if (rc != EW_OK) {
        pthread_mutex_unlock(&reg->lock);
        return rc;
    }

    const char *types = method_getTypeEncoding(method);
    IMP orig_imp = method_getImplementation(method);
    if (!types || !orig_imp) {
        pthread_mutex_unlock(&reg->lock);
        return EW_ERR_RUNTIME;
    }

    /* Write out_orig_imp BEFORE activating replacement so concurrent callers immediately see it. */
    if (out_orig_imp) {
        __atomic_store_n(out_orig_imp, orig_imp, __ATOMIC_RELEASE);
    }

    BOOL added = class_addMethod(cls, sel, replacement_imp, types);
    if (!added) {
        IMP prev = method_setImplementation(method, replacement_imp);
        if (prev && prev != orig_imp) {
            orig_imp = prev;
            if (out_orig_imp) {
                __atomic_store_n(out_orig_imp, orig_imp, __ATOMIC_RELEASE);
            }
        }
    }

    ew_hook_entry_t *entry = &reg->entries[reg->count++];
    memset(entry, 0, sizeof(*entry));
    entry->handle = reg->next_handle++;
    entry->kind = EW_HOOK_KIND_OBJC;
    entry->active = true;
    entry->objc_cls = cls;
    entry->objc_sel = sel;
    entry->objc_orig_imp = orig_imp;
    entry->objc_replacement_imp = replacement_imp;

    if (out_handle) *out_handle = entry->handle;
    pthread_mutex_unlock(&reg->lock);
    return EW_OK;
}

static bool symbol_matches(const char *macho_name, const char *target_name) {
    if (!macho_name || !target_name) return false;
    if (strcmp(macho_name, target_name) == 0) return true;
    if (macho_name[0] == '_' && strcmp(macho_name + 1, target_name) == 0) return true;
    return false;
}

static bool is_rebindable_segment(const char *segname) {
    return (strncmp(segname, "__DATA", 6) == 0 || strncmp(segname, "__AUTH", 6) == 0);
}

static int rebind_image_slots(
    const struct mach_header_64 *header,
    intptr_t slide,
    const char *symbol_name,
    void *replacement_fn,
    ew_hook_entry_t *entry,
    void **out_first_orig
) {
    if (!header || header->magic != MH_MAGIC_64) return 0;

    const struct segment_command_64 *linkedit_seg = NULL;
    const struct symtab_command *symtab_cmd = NULL;
    const struct dysymtab_command *dysymtab_cmd = NULL;

    const uint8_t *cursor = (const uint8_t *)(header + 1);
    for (uint32_t i = 0; i < header->ncmds; ++i) {
        const struct load_command *lc = (const struct load_command *)cursor;
        if (lc->cmd == LC_SEGMENT_64) {
            const struct segment_command_64 *seg = (const struct segment_command_64 *)lc;
            if (strncmp(seg->segname, "__LINKEDIT", 10) == 0) {
                linkedit_seg = seg;
            }
        } else if (lc->cmd == LC_SYMTAB) {
            symtab_cmd = (const struct symtab_command *)lc;
        } else if (lc->cmd == LC_DYSYMTAB) {
            dysymtab_cmd = (const struct dysymtab_command *)lc;
        }
        cursor += lc->cmdsize;
    }

    if (!linkedit_seg || !symtab_cmd || !dysymtab_cmd || dysymtab_cmd->nindirectsyms == 0) {
        return 0;
    }

    uintptr_t linkedit_base = (uintptr_t)slide + (uintptr_t)linkedit_seg->vmaddr - (uintptr_t)linkedit_seg->fileoff;
    const struct nlist_64 *symtab = (const struct nlist_64 *)(linkedit_base + symtab_cmd->symoff);
    const char *strtab = (const char *)(linkedit_base + symtab_cmd->stroff);
    const uint32_t *indirect_symtab = (const uint32_t *)(linkedit_base + dysymtab_cmd->indirectsymoff);

    int patched_here = 0;
    cursor = (const uint8_t *)(header + 1);
    for (uint32_t i = 0; i < header->ncmds; ++i) {
        const struct load_command *lc = (const struct load_command *)cursor;
        if (lc->cmd == LC_SEGMENT_64) {
            const struct segment_command_64 *seg = (const struct segment_command_64 *)lc;
            if (is_rebindable_segment(seg->segname)) {
                const struct section_64 *sects = (const struct section_64 *)(seg + 1);
                for (uint32_t j = 0; j < seg->nsects; ++j) {
                    const struct section_64 *sect = &sects[j];
                    uint32_t stype = sect->flags & SECTION_TYPE;
                    if (stype != S_LAZY_SYMBOL_POINTERS && stype != S_NON_LAZY_SYMBOL_POINTERS) {
                        continue;
                    }
                    uint32_t ind_off = sect->reserved1;
                    size_t nptrs = (size_t)(sect->size / sizeof(void *));
                    if ((uint64_t)ind_off + nptrs > dysymtab_cmd->nindirectsyms) {
                        continue;
                    }
                    bool is_auth_slot = (
                        strncmp(sect->sectname, "__auth_got", 10) == 0 ||
                        strncmp(sect->sectname, "__auth_ptr", 10) == 0
                    );
                    void **slot_table = (void **)((uintptr_t)slide + (uintptr_t)sect->addr);
                    for (size_t k = 0; k < nptrs; ++k) {
                        uint32_t sym_idx = indirect_symtab[ind_off + k];
                        if (sym_idx == INDIRECT_SYMBOL_ABS ||
                            sym_idx == INDIRECT_SYMBOL_LOCAL ||
                            sym_idx == (INDIRECT_SYMBOL_LOCAL | INDIRECT_SYMBOL_ABS) ||
                            sym_idx >= symtab_cmd->nsyms) {
                            continue;
                        }
                        uint32_t strx = symtab[sym_idx].n_un.n_strx;
                        if (strx >= symtab_cmd->strsize) continue;
                        const char *sname = strtab + strx;
                        if (!symbol_matches(sname, symbol_name)) continue;

                        void **slot_addr = &slot_table[k];
                        uintptr_t orig_raw = __atomic_load_n((uintptr_t *)slot_addr, __ATOMIC_ACQUIRE);
                        void *orig_c_fn = read_slot_as_c_fn(slot_addr, is_auth_slot);
                        if (out_first_orig && *out_first_orig == NULL && orig_c_fn != NULL) {
                            __atomic_store_n(out_first_orig, orig_c_fn, __ATOMIC_RELEASE);
                        }
                        uintptr_t patched_raw = encode_c_fn_for_slot(slot_addr, replacement_fn, is_auth_slot);
                        if (entry_append_slot(entry, slot_addr, orig_raw, patched_raw, is_auth_slot) != EW_OK) {
                            return -1;
                        }
                        if (write_slot_raw(slot_addr, patched_raw) != EW_OK) {
                            entry->slot_count -= 1;
                            return -1;
                        }
                        patched_here += 1;
                    }
                }
            }
        }
        cursor += lc->cmdsize;
    }
    return patched_here;
}

int ew_hook_c_rebind(
    ew_hook_registry_t *reg,
    const char *image_substr_or_null,
    const char *symbol_name,
    void *replacement_fn,
    void **out_orig_fn,
    ew_hook_handle_t *out_handle
) {
    if (out_orig_fn) *out_orig_fn = NULL;
    if (out_handle) *out_handle = EW_HOOK_HANDLE_INVALID;
    if (!reg || !reg->initialized || !symbol_name || !symbol_name[0] || !replacement_fn) {
        return EW_ERR_INVALID_ARG;
    }

    /* Resolve fallback original C symbol via dlsym before patching so replacement can call it immediately. */
    const char *dlsym_name = (symbol_name[0] == '_') ? (symbol_name + 1) : symbol_name;
    void *fallback_orig = dlsym(RTLD_DEFAULT, dlsym_name);
    if (out_orig_fn && fallback_orig) {
        __atomic_store_n(out_orig_fn, fallback_orig, __ATOMIC_RELEASE);
    }

    Dl_info self_info;
    memset(&self_info, 0, sizeof(self_info));
    (void)dladdr((const void *)&ew_hook_c_rebind, &self_info);

    pthread_mutex_lock(&reg->lock);
    int rc = registry_reserve_locked(reg);
    if (rc != EW_OK) {
        pthread_mutex_unlock(&reg->lock);
        return rc;
    }

    ew_hook_entry_t tmp;
    memset(&tmp, 0, sizeof(tmp));
    tmp.kind = EW_HOOK_KIND_C_REBIND;
    void *first_orig = NULL;

    uint32_t img_count = _dyld_image_count();
    for (uint32_t idx = 0; idx < img_count; ++idx) {
        const struct mach_header *mh = _dyld_get_image_header(idx);
        const char *img_name = _dyld_get_image_name(idx);
        if (!mh || !img_name) continue;
        /* When no filter is given, skip our own dylib image and dyld shared cache system libraries;
         * when image_substr_or_null is explicitly provided, honor the caller's target image filter.
         */
        if (image_substr_or_null && image_substr_or_null[0] != '\0') {
            if (strstr(img_name, image_substr_or_null) == NULL) continue;
        } else {
            if (self_info.dli_fbase && (const void *)mh == self_info.dli_fbase) continue;
            if (strncmp(img_name, "/usr/lib/", 9) == 0 ||
                strncmp(img_name, "/System/Library/Frameworks/", 27) == 0 ||
                strncmp(img_name, "/System/Library/PrivateFrameworks/", 34) == 0) {
                continue;
            }
        }
        intptr_t slide = _dyld_get_image_vmaddr_slide(idx);
        int n = rebind_image_slots(
            (const struct mach_header_64 *)mh, slide, symbol_name, replacement_fn, &tmp, &first_orig
        );
        if (n < 0) {
            /* Roll back partially patched slots cleanly. */
            for (size_t s = tmp.slot_count; s > 0; --s) {
                (void)write_slot_raw(tmp.slots[s - 1].slot_addr, tmp.slots[s - 1].orig_raw);
            }
            free(tmp.slots);
            pthread_mutex_unlock(&reg->lock);
            return EW_ERR_RUNTIME;
        }
    }

    if (tmp.slot_count == 0) {
        free(tmp.slots);
        pthread_mutex_unlock(&reg->lock);
        return EW_ERR_NOT_FOUND;
    }

    if (out_orig_fn && first_orig != NULL) {
        __atomic_store_n(out_orig_fn, first_orig, __ATOMIC_RELEASE);
    }

    tmp.handle = reg->next_handle++;
    tmp.active = true;
    reg->entries[reg->count++] = tmp;
    if (out_handle) *out_handle = tmp.handle;
    pthread_mutex_unlock(&reg->lock);
    return EW_OK;
}

int ew_hook_revert(ew_hook_registry_t *reg, ew_hook_handle_t handle) {
    if (!reg || !reg->initialized || handle == EW_HOOK_HANDLE_INVALID) {
        return EW_ERR_INVALID_ARG;
    }
    pthread_mutex_lock(&reg->lock);
    int rc = EW_ERR_NOT_FOUND;
    for (size_t i = reg->count; i > 0; --i) {
        if (reg->entries[i - 1].handle == handle) {
            if (!reg->entries[i - 1].active) {
                rc = EW_OK;
            } else {
                rc = revert_entry_locked(reg, i - 1);
            }
            break;
        }
    }
    pthread_mutex_unlock(&reg->lock);
    return rc;
}

int ew_hooks_revert_all(ew_hook_registry_t *reg) {
    if (!reg || !reg->initialized) return EW_ERR_INVALID_ARG;
    pthread_mutex_lock(&reg->lock);
    int rc = EW_OK;
    /* Strict LIFO reverse-order revert so stacked hooks unwind cleanly with zero residual stubs. */
    for (size_t i = reg->count; i > 0; --i) {
        if (reg->entries[i - 1].active) {
            int r = revert_entry_locked(reg, i - 1);
            if (r != EW_OK) rc = r;
        }
    }
    reg->count = 0;
    pthread_mutex_unlock(&reg->lock);
    return rc;
}

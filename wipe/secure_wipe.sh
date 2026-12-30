#!/bin/bash

# Disknot wipe script
# Version: 2.3.0
#
# WARNING: This script will PERMANENTLY DESTROY all data on the specified drive!
#
# Performs a multi-pass secure wipe. If the drive supports it, this includes
# the hardware-based NVMe Sanitize command.
#
# Passes:
# 1. NVMe Sanitize (if supported)
# 2. Overwrite with zeros
# 3. Overwrite with ones (0xFF)
# 4. Overwrite with zeros
# 5. NVMe Sanitize (if supported)
# 6. Overwrite with zeros (final)

# --- Configuration ---
# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
MAGENTA='\033[0;35m'
NC='\033[0m' # No Color

# --- Helper Functions ---

# Function to print colored output with a timestamp
print_status() {
    echo -e "${BLUE}[$(date '+%Y-%m-%d %H:%M:%S')]${NC} $1"
}

print_warning() {
    echo -e "${YELLOW}[WARNING]${NC} $1"
}

print_error() {
    echo -e "${RED}[ERROR]${NC} $1"
}

print_success() {
    echo -e "${GREEN}[SUCCESS]${NC} $1"
}

print_info() {
    echo -e "${CYAN}[INFO]${NC} $1"
}

# Function to print a formatted pass header
print_pass() {
    echo -e "\n${MAGENTA}============================================="
    echo -e " PASS $1: $2"
    echo -e "=============================================${NC}\n"
}

# Helper to verify the target drive is not hosting the running OS or active swap
refuse_if_system_disk() {
    local drive=$1
    local target_kname
    target_kname=$(lsblk -d -n -o KNAME "$drive" 2>/dev/null | head -n1 | tr -d '[:space:]')
    if [[ -z "$target_kname" ]]; then
        print_error "Could not determine kernel name for '$drive'. Refusing to wipe."
        exit 1
    fi

    local mp source disk
    local critical_mounts=(/ /usr /boot /boot/efi /etc /var)
    for mp in "${critical_mounts[@]}"; do
        while IFS= read -r source; do
            source="${source%%\[*}"
            [[ "$source" == /dev/* ]] || continue
            while IFS= read -r disk; do
                if [[ "$disk" == "$target_kname" ]]; then
                    print_error "Refusing to wipe '$drive': it hosts critical mount '$mp'."
                    exit 1
                fi
            done < <(lsblk -s -n -l -o KNAME,TYPE "$source" 2>/dev/null | awk '$2 == "disk" {print $1}')
        done < <(findmnt -n -o SOURCE "$mp" 2>/dev/null || true)
    done

    if [[ -r /proc/swaps ]]; then
        local swap_src swap_type mount_src
        while read -r swap_src swap_type _ _ _; do
            [[ "$swap_src" == "Filename" || -z "$swap_src" ]] && continue
            if [[ "$swap_type" == "file" ]]; then
                mount_src=$(findmnt -n -o SOURCE -T "$swap_src" 2>/dev/null | head -n1)
                swap_src="${mount_src%%\[*}"
            fi
            [[ "$swap_src" == /dev/* ]] || continue
            while IFS= read -r disk; do
                if [[ "$disk" == "$target_kname" ]]; then
                    print_error "Refusing to wipe '$drive': it backs active swap."
                    exit 1
                fi
            done < <(lsblk -s -n -l -o KNAME,TYPE "$swap_src" 2>/dev/null | awk '$2 == "disk" {print $1}')
        done < /proc/swaps
    fi
}

# Function to monitor the progress of an NVMe sanitize operation
monitor_sanitize() {
    local drive=$1
    print_status "Monitoring sanitize progress..."

    while true; do
        sleep 5

        # Get sanitize status log
        local status_output
        if ! status_output=$(nvme sanitize-log "$drive" 2>&1); then
            print_error "Failed to read nvme sanitize-log for $drive:"
            echo "$status_output" >&2
            return 1
        fi

        local progress raw_status sstat_val state
        progress=$(echo "$status_output" | grep -iE '^\s*(sprog|sanitize progress(\s*\(sprog\))?)\s*:' | head -n1 | grep -oE '[0-9]+\s*$' | tr -d '[:space:]' || true)
        raw_status=$(echo "$status_output" | grep -iE '^\s*(sstat|sanitize status(\s*\(sstat\))?)\s*:' | head -n1 | grep -oE '(0x)?[0-9a-fA-F]+\s*$' | tr -d '[:space:]' || true)

        if [[ -z "$raw_status" ]]; then
            print_error "Could not parse SSTAT from nvme sanitize-log output."
            echo "$status_output" >&2
            return 1
        fi

        if [[ "$raw_status" == 0x* || "$raw_status" == 0X* ]]; then
            sstat_val=$(( raw_status ))
        else
            sstat_val=$(( 16#$raw_status ))
        fi
        state=$(( sstat_val & 7 ))

        # NVMe sanitize SSTAT bits [2:0]: 0=never, 1=success, 2=in-progress, 3=failed, 4=success (no-dealloc)
        case "$state" in
            1|4)
                echo
                print_success "Sanitize completed! (sstat=$raw_status)"
                echo "$status_output" | grep -iE "sprog|sstat" || true
                return 0
                ;;
            2)
                if [[ "$progress" =~ ^[0-9]+$ ]] && [[ "$progress" -gt 0 ]]; then
                    local percent=$(( (progress * 100) / 65536 ))
                    printf "\rProgress: %d%% " "$percent"
                else
                    echo -n "."
                fi
                ;;
            3)
                echo
                print_error "Sanitize failed (sstat=$raw_status)!"
                echo "$status_output" | grep -iE "sprog|sstat" || true
                return 1
                ;;
            *)
                echo
                print_error "Unexpected sanitize state $state (sstat=$raw_status)!"
                echo "$status_output" | grep -iE "sprog|sstat" || true
                return 1
                ;;
        esac
    done
}

# Helper to unmount all mounted partitions on the target drive (deepest mountpoints first)
unmount_drive_partitions() {
    local drive=$1
    local lsblk_out
    if ! lsblk_out=$(lsblk -ln -o PATH,MOUNTPOINT "$drive" 2>/dev/null); then
        print_error "Failed to query mountpoints for '$drive'."
        return 1
    fi

    local path mp
    while IFS=$'\t' read -r path mp; do
        [[ -n "$mp" ]] || continue
        if ! umount "$mp"; then
            print_error "Failed to unmount '$mp' ($path) on $drive."
            return 1
        fi
    done < <(
        printf '%s\n' "$lsblk_out" \
            | awk 'NF>=2 {p=$1; sub(/^[^[:space:]]+[[:space:]]+/, ""); print length($0) "\t" p "\t" $0}' \
            | sort -rn \
            | cut -f2-
    )

    sync
    sleep 1

    local remaining
    remaining=$(lsblk -ln -o MOUNTPOINT "$drive" 2>/dev/null | grep -E '[^[:space:]]' || true)
    if [[ -n "$remaining" ]]; then
        print_error "Drive '$drive' still has mounted partitions:"
        printf '%s\n' "$remaining" >&2
        return 1
    fi
    return 0
}

# Helper to overwrite every byte of the target drive with zeros or ones (0xFF)
write_pattern() {
    local drive=$1
    local pattern=$2
    local drive_size=$3

    if [[ "$pattern" != "zeros" && "$pattern" != "ones" ]]; then
        print_error "Unsupported overwrite pattern: '$pattern'"
        return 1
    fi
    if [[ ! "$drive_size" =~ ^[0-9]+$ ]] || (( drive_size <= 0 )); then
        print_error "Invalid drive size '$drive_size' for '$drive'."
        return 1
    fi

    local sector_size
    sector_size=$(blockdev --getss "$drive" 2>/dev/null | tr -d '[:space:]' || true)
    if [[ ! "$sector_size" =~ ^[0-9]+$ ]] || (( sector_size <= 0 || 1048576 % sector_size != 0 )); then
        sector_size=512
    fi

    local full_mb=$(( drive_size / 1048576 ))
    local rem=$(( drive_size % 1048576 ))
    local dd_rc=0

    if (( full_mb > 0 )); then
        if [[ "$pattern" == "zeros" ]]; then
            dd if=/dev/zero of="$drive" bs=1M count="$full_mb" \
                iflag=fullblock oflag=direct conv=fsync,notrunc status=progress
            dd_rc=$?
        else
            LC_ALL=C tr '\000' '\377' < /dev/zero \
                | dd of="$drive" bs=1M count="$full_mb" \
                    iflag=fullblock oflag=direct conv=fsync,notrunc status=progress
            dd_rc=${PIPESTATUS[1]}
        fi
        if (( dd_rc != 0 )); then
            print_error "Overwrite ($pattern, main body) failed with exit code $dd_rc."
            return "$dd_rc"
        fi
    fi

    if (( rem > 0 )); then
        local offset=$(( full_mb * 1048576 ))
        if (( rem % sector_size == 0 )); then
            local seek_sectors=$(( offset / sector_size ))
            local count_sectors=$(( rem / sector_size ))
            if [[ "$pattern" == "zeros" ]]; then
                dd if=/dev/zero of="$drive" bs="$sector_size" \
                    seek="$seek_sectors" count="$count_sectors" \
                    iflag=fullblock oflag=direct conv=fsync,notrunc status=none
                dd_rc=$?
            else
                LC_ALL=C tr '\000' '\377' < /dev/zero \
                    | dd of="$drive" bs="$sector_size" \
                        seek="$seek_sectors" count="$count_sectors" \
                        iflag=fullblock oflag=direct conv=fsync,notrunc status=none
                dd_rc=${PIPESTATUS[1]}
            fi
        else
            if [[ "$pattern" == "zeros" ]]; then
                dd if=/dev/zero of="$drive" bs=1 \
                    seek="$offset" count="$rem" \
                    iflag=fullblock conv=fsync,notrunc status=none
                dd_rc=$?
            else
                LC_ALL=C tr '\000' '\377' < /dev/zero \
                    | dd of="$drive" bs=1 \
                        seek="$offset" count="$rem" \
                        iflag=fullblock conv=fsync,notrunc status=none
                dd_rc=${PIPESTATUS[1]}
            fi
        fi
        if (( dd_rc != 0 )); then
            print_error "Overwrite ($pattern, tail $rem bytes) failed with exit code $dd_rc."
            return "$dd_rc"
        fi
    fi

    return 0
}

# --- Main Script Logic ---
main() {
    echo "NVMe Secure Wipe Script v2.3.0"
    echo "Paranoid multi-pass drive sanitization tool"
    echo

    # 1. Prerequisite Checks
    if [[ $EUID -ne 0 ]]; then
        print_error "This script must be run as root."
        exit 1
    fi

    if ! command -v nvme &> /dev/null; then
        print_error "nvme-cli is not installed. Please install it (e.g., 'sudo apt install nvme-cli')."
        exit 1
    fi

    if [[ $# -eq 0 ]]; then
        print_error "Usage: $0 /dev/nvmeX[n_]"
        echo "Available NVMe drives:"
        nvme list 2>/dev/null || echo "No NVMe drives found."
        exit 1
    fi

    DRIVE=$1

    # 2. Drive Validation and Information Gathering
    if [[ ! -b "$DRIVE" ]]; then
        print_error "Drive '$DRIVE' is not a valid block device or does not exist."
        exit 1
    fi

    local dev_type
    dev_type=$(lsblk -d -n -o TYPE "$DRIVE" 2>/dev/null | head -n1 | tr -d '[:space:]' || true)
    if [[ "$dev_type" == "part" ]]; then
        print_error "Refusing to wipe '$DRIVE': target is a partition, not a whole disk."
        exit 1
    fi

    refuse_if_system_disk "$DRIVE"

    # Check for Sanitize support BEFORE asking for confirmation
    print_status "Checking if drive supports the NVMe Sanitize command..."
    local raw_sanicap sanicap_val
    raw_sanicap=$(nvme id-ctrl "$DRIVE" 2>/dev/null | grep -iE '^\s*sanicap\s*:' | head -n1 | grep -oE '(0x[0-9a-fA-F]+|[0-9]+)\s*$' | tr -d '[:space:]' || echo "0")
    sanicap_val=$(( ${raw_sanicap:-0} ))

    # NVMe SANICAP bit 1 (0x2) = Block Erase Sanitize Operation Supported
    SANITIZE_SUPPORTED=0
    if (( (sanicap_val & 2) != 0 )); then
        print_success "Drive supports NVMe Sanitize Block Erase (sanicap=$raw_sanicap)."
        SANITIZE_SUPPORTED=1
    else
        print_warning "Drive does not support NVMe Sanitize Block Erase (sanicap=$raw_sanicap)."
        print_warning "Hardware erase passes will be skipped."
    fi

    local drive_size
    drive_size=$(blockdev --getsize64 "$DRIVE" 2>/dev/null | tr -d '[:space:]' || true)
    if [[ ! "$drive_size" =~ ^[0-9]+$ ]] || (( drive_size <= 0 )); then
        drive_size=$(lsblk -b -n -d -o SIZE "$DRIVE" 2>/dev/null | head -n1 | tr -d '[:space:]' || true)
    fi
    if [[ ! "$drive_size" =~ ^[0-9]+$ ]] || (( drive_size <= 0 )); then
        print_error "Could not determine valid byte size for '$DRIVE'."
        exit 1
    fi
    local drive_size_gb=$((drive_size / 1024 / 1024 / 1024))
    local drive_size_tb
    drive_size_tb=$(awk "BEGIN {printf \"%.1f\", $drive_size_gb / 1024}")

    # 3. Final Confirmation
    echo
    print_warning "======================================================="
    print_warning "          CRITICAL WARNING - DATA DESTRUCTION"
    print_warning "======================================================="
    print_warning "This will PERMANENTLY DESTROY ALL DATA on:"
    print_warning "  → Drive: $DRIVE"
    print_warning "  → Size:  ${drive_size_gb} GB (${drive_size_tb} TB)"
    print_warning ""
    print_warning "This action is IRREVERSIBLE!"
    print_warning "======================================================="
    echo
    print_info "Current drive partitions:"
    lsblk "$DRIVE" 2>/dev/null
    echo

    read -rp "Type 'DESTROY' to continue: " confirmation
    if [[ "$confirmation" != "DESTROY" ]]; then
        print_error "Operation cancelled by user."
        exit 1
    fi

    # 4. Secure Wipe Execution
    local start_time=$SECONDS
    print_success "Starting multi-pass secure wipe of $DRIVE"
    echo

    print_status "Unmounting all partitions on $DRIVE..."
    if ! unmount_drive_partitions "$DRIVE"; then
        exit 1
    fi

    # --- PASS 1: First Sanitize ---
    if [ "$SANITIZE_SUPPORTED" -eq 1 ]; then
        print_pass "1/6" "NVMe Sanitize (First Hardware Erase)"
        print_status "Starting Block Erase sanitize operation (--sanact=2)..."
        if ! nvme sanitize "$DRIVE" --sanact=2; then
            print_error "Failed to start NVMe Sanitize. Check drive status."
            exit 1
        fi
        sleep 2
        if ! monitor_sanitize "$DRIVE"; then
            exit 1
        fi
    else
        print_pass "1/6" "NVMe Sanitize (SKIPPED)"
        print_info "Drive does not support this feature."
    fi
    echo

    # --- PASS 2: Write Zeros (First) ---
    print_pass "2/6" "Overwrite with Zeros (First Pass)"
    print_status "Writing zeros to entire drive..."
    if ! write_pattern "$DRIVE" zeros "$drive_size"; then
        exit 1
    fi
    print_success "First zero-write pass completed."
    echo

    # --- PASS 3: Write Ones (0xFF) ---
    print_pass "3/6" "Overwrite with Ones (0xFF Pattern)"
    print_status "Writing ones (0xFF) to entire drive..."
    if ! write_pattern "$DRIVE" ones "$drive_size"; then
        exit 1
    fi
    print_success "Ones-write pass completed."
    echo

    # --- PASS 4: Write Zeros (Second) ---
    print_pass "4/6" "Overwrite with Zeros (Second Pass)"
    print_status "Writing zeros to entire drive again..."
    if ! write_pattern "$DRIVE" zeros "$drive_size"; then
        exit 1
    fi
    print_success "Second zero-write pass completed."
    echo

    # --- PASS 5: Second Sanitize ---
    if [ "$SANITIZE_SUPPORTED" -eq 1 ]; then
        print_pass "5/6" "NVMe Sanitize (Second Hardware Erase)"
        print_status "Starting second Block Erase sanitize operation..."
        if ! nvme sanitize "$DRIVE" --sanact=2; then
            print_error "Failed to start second NVMe Sanitize. Check drive status."
            exit 1
        fi
        sleep 2
        if ! monitor_sanitize "$DRIVE"; then
            exit 1
        fi
    else
        print_pass "5/6" "NVMe Sanitize (SKIPPED)"
        print_info "Drive does not support this feature."
    fi
    echo

    # --- PASS 6: Final Zero Write ---
    print_pass "6/6" "Final Overwrite with Zeros"
    print_status "Writing zeros to entire drive (final pass)..."
    if ! write_pattern "$DRIVE" zeros "$drive_size"; then
        exit 1
    fi
    print_success "Final zero-write pass completed."
    echo

    # 5. Completion Summary
    local total_time=$((SECONDS - start_time))
    local hours=$((total_time / 3600))
    local minutes=$(((total_time % 3600) / 60))
    local seconds=$((total_time % 60))

    echo
    print_success "======================================================="
    print_success "         SECURE WIPE COMPLETED SUCCESSFULLY"
    print_success "======================================================="
    print_success "Drive: $DRIVE (${drive_size_gb} GB)"
    print_success "Total Time: ${hours}h ${minutes}m ${seconds}s"
    print_success "-------------------------------------------------------"
    print_success "  ✓ Pass 1: NVMe Sanitize ($( [ $SANITIZE_SUPPORTED -eq 1 ] && echo "DONE" || echo "SKIPPED" ))"
    print_success "  ✓ Pass 2: Zero Overwrite"
    print_success "  ✓ Pass 3: Ones (0xFF) Overwrite"
    print_success "  ✓ Pass 4: Zero Overwrite"
    print_success "  ✓ Pass 5: NVMe Sanitize ($( [ $SANITIZE_SUPPORTED -eq 1 ] && echo "DONE" || echo "SKIPPED" ))"
    print_success "  ✓ Pass 6: Final Zero Overwrite"
    print_success "======================================================="
    echo
    print_info "You can perform a spot check to verify the wipe (should show all zeros):"
    echo -e "${CYAN}sudo dd if=$DRIVE bs=512 count=20 | hexdump -C${NC}"
    echo
}

# Run the main function only when executed directly (so tests can source helpers)
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi

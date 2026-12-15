// Simulation only: skip the long empty-prefix counter history. A VPI deposit
// leaves next_tag under its sole RTL writer, unlike force/release on an FF.
#include <vpi_user.h>

extern "C" int seed_ledger_suffix() {
  char path[] = "tb_cu_terminal_credit.ledger.next_tag";
  vpiHandle counter = vpi_handle_by_name(path, nullptr);
  if (!counter || vpi_get(vpiSize, counter) != 32) return 0;
  s_vpi_value value{};
  value.format = vpiIntVal;
  value.value.integer = -2;
  vpi_put_value(counter, &value, nullptr, vpiNoDelay);
  vpi_release_handle(counter);
  return 1;
}

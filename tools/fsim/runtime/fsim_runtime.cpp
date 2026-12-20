// Copyright © 2019-2023
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
// http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

// fsim: the scope functions of the DPI (IEEE 1800, Annex H.9) that imported C
// code may call. The model's DPI calls carry no scope (the front end imports
// none): every call runs in the one scope of the model, named after its top.
// Weak, so a harness that links a simulator runtime of its own keeps that one's.

extern "C" {
extern const char* const fsim_scope_name;

__attribute__((weak)) void* svGetScope() { return const_cast<char*>(fsim_scope_name); }
__attribute__((weak)) void* svSetScope(void* scope) { (void)scope; return const_cast<char*>(fsim_scope_name); }
__attribute__((weak)) const char* svGetNameFromScope(const void* scope) { (void)scope; return fsim_scope_name; }
__attribute__((weak)) void* svGetScopeFromName(const char* name) { (void)name; return const_cast<char*>(fsim_scope_name); }
}

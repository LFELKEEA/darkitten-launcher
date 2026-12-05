/*
 * 启动器专用的 cubiomes 包装层。
 *
 * 编译（MinGW-w64 / GCC，MSVC 不支持 cubiomes）：
 *   gcc -O2 -shared -o cubiomes_dk.dll dk_cubiomes.c <cubiomes>/*.c -I<cubiomes>
 *
 * 只暴露两个查询函数，把 Generator 等大结构体留在 C 侧，Python 通过
 * ctypes 调用即可，不需要复刻结构体布局。
 *
 * 每个结果写出 5 个 int32：blockX, blockZ, regionX, regionZ, reserved。
 * 坐标单位是方块；region 是结构网格区域编号。
 */

#include "finders.h"
#include "generator.h"
#include "biomenoise.h"

#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#ifdef _WIN32
#define DK_API __declspec(dllexport)
#else
#define DK_API __attribute__((visibility("default")))
#endif

static int dk_dim_of(int structureType)
{
    switch (structureType)
    {
    case Fortress:
    case Bastion:
    case Ruined_Portal_N:
        return DIM_NETHER;
    case End_City:
    case End_Gateway:
    case End_Island:
        return DIM_END;
    default:
        return DIM_OVERWORLD;
    }
}

DK_API const char *dk_cubiomes_version(void)
{
    return "xpple/cubiomes";
}

/* 该 MC 版本是否存在这种结构（getStructureConfig 有无配置）。 */
DK_API int dk_structure_supported(int mc, int structureType)
{
    StructureConfig sc;
    return getStructureConfig(structureType, mc, &sc) ? 1 : 0;
}

/* 直接取某个区域的原版结构起点（方块坐标，未做生物群系校验）。 */
DK_API int dk_get_structure_pos(
    int mc,
    uint64_t seed,
    int structureType,
    int regX,
    int regZ,
    int32_t *outBlockX,
    int32_t *outBlockZ)
{
    Pos pos;
    if (!getStructurePos(structureType, mc, seed, regX, regZ, &pos))
        return 0;
    if (outBlockX)
        *outBlockX = (int32_t)pos.x;
    if (outBlockZ)
        *outBlockZ = (int32_t)pos.z;
    return 1;
}

/*
 * 在半径为 regRadius 的结构网格里找真正能生成的位置。
 *
 * 以中心为起点按环向外扫描：先近后远，凑够 maxResults 就停。
 * 每个候选都会跑 isViableStructurePos（生物群系），
 * 1.18+ 的沙漠神殿/丛林神庙/林地府邸再加 isViableStructureTerrain，
 * 末地城加 isViableEndCityTerrain。
 *
 * genFlags 是 setupGenerator 的标志（LARGE_BIOMES 等），
 * 返回写入的结果条数。
 */
DK_API int dk_find_structures(
    int mc,
    uint64_t seed,
    int structureType,
    int regRadius,
    uint32_t genFlags,
    int32_t *out,
    int maxResults)
{
    if (!out || maxResults <= 0)
        return 0;
    if (regRadius < 0)
        regRadius = 0;
    if (regRadius > 64)
        regRadius = 64;

    int dim = dk_dim_of(structureType);
    Generator g;
    setupGenerator(&g, mc, genFlags);
    applySeed(&g, dim, seed);

    int checkTerrain = 0;
    if (mc >= MC_1_18 &&
        (structureType == Desert_Pyramid ||
         structureType == Jungle_Temple ||
         structureType == Mansion))
        checkTerrain = 1;

    int checkEndTerrain = (structureType == End_City && dim == DIM_END);
    SurfaceNoise sn;
    if (checkEndTerrain)
    {
        memset(&sn, 0, sizeof(sn));
        initSurfaceNoise(&sn, DIM_END, seed, mc);
    }

    int count = 0;
    for (int ring = 0; ring <= regRadius && count < maxResults; ++ring)
    {
        for (int rz = -ring; rz <= ring && count < maxResults; ++rz)
        {
            for (int rx = -ring; rx <= ring && count < maxResults; ++rx)
            {
                if (ring > 0 && abs(rx) != ring && abs(rz) != ring)
                    continue;

                Pos pos;
                if (!getStructurePos(structureType, mc, seed, rx, rz, &pos))
                    continue;
                if (!isViableStructurePos(structureType, &g, pos.x, pos.z, 0))
                    continue;
                if (checkTerrain &&
                    !isViableStructureTerrain(structureType, &g, pos.x, pos.z))
                    continue;
                if (checkEndTerrain &&
                    !isViableEndCityTerrain(&g, &sn, pos.x, pos.z))
                    continue;

                int32_t *slot = out + (size_t)count * 5;
                slot[0] = (int32_t)pos.x;
                slot[1] = (int32_t)pos.z;
                slot[2] = (int32_t)rx;
                slot[3] = (int32_t)rz;
                slot[4] = 0;
                ++count;
            }
        }
    }
    return count;
}

/*
 * 废弃矿井：和区域网格无关，按区块扫描。
 * chunkRadius 是区块半径，结果写方块坐标（区块左边缘）。
 */
DK_API int dk_find_mineshafts(
    int mc,
    uint64_t seed,
    int chunkRadius,
    int32_t *out,
    int maxResults)
{
    if (!out || maxResults <= 0)
        return 0;
    if (chunkRadius < 0)
        chunkRadius = 0;
    if (chunkRadius > 4096)
        chunkRadius = 4096;

    const int step = 32;
    int count = 0;
    for (int cx0 = -chunkRadius; cx0 <= chunkRadius && count < maxResults; cx0 += step)
    {
        int cx1 = cx0 + step - 1;
        if (cx1 > chunkRadius)
            cx1 = chunkRadius;
        for (int cz0 = -chunkRadius; cz0 <= chunkRadius && count < maxResults; cz0 += step)
        {
            int cz1 = cz0 + step - 1;
            if (cz1 > chunkRadius)
                cz1 = chunkRadius;

            Pos buf[256];
            int want = maxResults - count;
            if (want > 256)
                want = 256;
            int got = getMineshafts(mc, seed, cx0, cz0, cx1, cz1, buf, want);
            if (got > want)
                got = want;
            for (int i = 0; i < got; ++i)
            {
                int32_t *slot = out + (size_t)count * 5;
                slot[0] = (int32_t)buf[i].x;
                slot[1] = (int32_t)buf[i].z;
                slot[2] = (int32_t)(buf[i].x >> 4);
                slot[3] = (int32_t)(buf[i].z >> 4);
                slot[4] = 0;
                ++count;
            }
        }
    }
    return count;
}

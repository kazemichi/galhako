# .gyu 封包文件说明

实际类型是无目录的封包资源文件。

元数据根是bmp。

​    

首部：

​	s8 magic[4];		// "GYU\x1a"

​	u32 mode;		// 位段，分高16位和低16位2组。bit0 - 是否有alpha数据；bit1 - alpha取值 [0, 255] (默认是 [0, 16])；bit24 - 无压缩；	bit25 - lzss压缩；bit26 - lzss压缩：

​	u32 key;		// MT19937伪随机数生成用种子（-1表示不使用MT19937伪随机数生成算法解密）

​	u32 bits_count;		// 色深

​	u32 width;		// 宽度

​	u32 height;		// 高度

​	u32 length;		// 数据长度

​	u32 alpha_length;	// alpha数据长度

​	u32 palette_colors;	// 调色版颜色数

​    

调色版数据：（如果有的话）

​	没有压缩，每象素对应4字节。

颜色数据：

​	编码方式依据mode字段。

alpha数据长度：（如果有的话）

​	编码方式依据mode字段。

坐标信息保存在原始gyu文件的末尾